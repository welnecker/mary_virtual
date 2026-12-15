from __future__ import annotations

"""OpenRouter chat adapter with bounded recovery for reasoning-heavy models.

Keep the proven Gemini 3 Flash behavior intact. Other models receive a
stage-aware output budget; an empty reasoning-only completion is retried with
a *different* budget/effort, never with the same exhausted configuration.
"""

from typing import Iterable
import hashlib
import json
import inspect
import logging
from time import perf_counter

import requests

from provider_catalog import provider_slug
from token_usage import _visible_text, _reasoning_exhausted
from token_usage import account_request, can_request, classify_call, make_usage_event, record, request_estimate


OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
_LOG = logging.getLogger(__name__)

# These are conservative pilot budgets, not guarantees or required spending.
# Never reduce a caller's explicitly larger max_tokens.
_COMPAT_MIN_TOKENS = {
    "SEMANTIC_DIRECTOR": 4500,
    "CONVERSATION_STATE": 1100,
    "REDACTOR": 2000,
    "REDACTOR_SCENE": 900,
    "INPUT_ROUTER": 900,
    "USER_UNDERSTANDING": 1300,
    "EMOTION_CLASSIFIER": 900,
}
_REASONING_FAMILIES = ("deepseek/", "xiaomi/", "z-ai/", "qwen/", "moonshotai/", "openai/", "anthropic/")
_MAX_RECOVERY_TOKENS = 9000
_INCOMPLETE_FINISH_REASONS = frozenset({"length", "error", "content_filter"})


class OpenRouterError(RuntimeError):
    pass


def _deepseek_v41_flash(model: str) -> bool:
    """The V4.1 Flash family exposes thinking controls, but not 'minimal'."""
    return model.lower().startswith("deepseek/deepseek-v4.1-flash")


def _mimo_v26_pro(model: str) -> bool:
    return model.lower() == "xiaomi/mimo-v2.6-pro"


def _preserve_gemini(model: str) -> bool:
    # Only Gemini uses the unchanged baseline. Gemma is a separate family.
    return model.lower().startswith("google/gemini-")


def _request_config(model: str, stage: str, requested_tokens: int, *, recovery: bool) -> dict:
    tokens = max(1, int(requested_tokens))
    if stage in {"DIRECTOR_ACTION", "DIRECTOR_SPEECH", "DIRECTOR_THOUGHT", "DIRECTOR_EVIDENCE"}:
        config = {"max_tokens": tokens}
        if _deepseek_v41_flash(model) or _mimo_v26_pro(model):
            config["reasoning"] = {"enabled": False}
        return config
    if _preserve_gemini(model):
        return {"max_tokens": tokens}

    if _mimo_v26_pro(model):
        # Test bounded thinking instead of unlimited thinking or disabling it.
        # Keep the director's minimum and any explicit caller budget. If the
        # upstream still consumes the whole allowance, retry without thinking.
        tokens = max(tokens, _COMPAT_MIN_TOKENS.get(stage, 1400), 3500 if recovery else 3000)
        return {
            "max_tokens": tokens,
            "reasoning": {"enabled": False} if recovery else {"max_tokens": 512},
        }

    minimum = _COMPAT_MIN_TOKENS.get(stage, 1400)
    if _deepseek_v41_flash(model) and stage == "SEMANTIC_DIRECTOR" and not recovery:
        minimum = 2600  # normal JSON report; retain larger explicit requests
    tokens = max(tokens, minimum)
    if recovery and not _deepseek_v41_flash(model):
        tokens = min(_MAX_RECOVERY_TOKENS, max(tokens + 1200, int(tokens * 1.65)))
    config = {"max_tokens": tokens}
    if _deepseek_v41_flash(model):
        # This workload needs *visible* speech/JSON, not a long private trace.
        # Disable thinking first; if the provider ignores that, retry with an
        # explicit, small reasoning budget rather than 7,425+ output tokens.
        config["reasoning"] = {"max_tokens": 768} if recovery else {"enabled": False}
        if recovery:
            config["max_tokens"] = max(tokens, 2600)
    elif model.lower().startswith(_REASONING_FAMILIES):
        # Effort is a gateway hint; some upstream providers ignore it.
        config["reasoning"] = {"effort": "minimal" if recovery else "low"}
    return config


def _scene_snapshot(payload: dict) -> dict:
    """Snapshot only the writer's outbound body. Exclude transport headers and responses."""
    messages = [{"role": m["role"], "content": m["content"]} for m in payload["messages"]]
    config = {k: payload[k] for k in ("model", "temperature", "max_tokens") if k in payload}
    for key, allowed in (("reasoning", ("enabled", "max_tokens", "effort")),
                         ("provider", ("order", "ignore", "sort", "allow_fallbacks"))):
        if isinstance(payload.get(key), dict):
            config[key] = {k: payload[key][k] for k in allowed if k in payload[key]}

    def encode(value):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    prompt = "\n\n".join(m["content"] for m in messages)
    context = ""
    for message in messages:
        _, marker, body = message["content"].partition("\n\nCONTEXTO ISOLADO\n")
        if marker and message["role"] in ("system", "user"):
            try:
                context = encode(json.loads(body))
            except ValueError:
                pass  # Keep the original messages even on an invalid context.
            break
    canonical = encode({**config, "messages": messages})
    return {
        "scene_prompt": prompt,
        "scene_messages_json": encode(messages),
        "scene_context_json": context,
        "scene_config_json": encode(config),
        "scene_request_sha256": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
    }


def chat(
    *,
    api_key: str,
    model: str,
    messages: list[dict[str, str]],
    temperature: float = 0.9,
    max_tokens: int = 700,
    fallback_model: str | None = None,
    call_type: str = "",
) -> str:
    if not api_key:
        raise OpenRouterError("OPENROUTER_API_KEY não configurada.")
    if not model:
        raise OpenRouterError("Modelo não informado.")

    candidates: Iterable[str] = [model] + (
        [fallback_model] if fallback_model and fallback_model != model else []
    )
    last_error: Exception | None = None
    caller = inspect.currentframe().f_back
    stage = classify_call(caller.f_code.co_filename if caller else "", call_type=call_type)
    del caller

    scene = stage == "REDACTOR_SCENE"
    sent = 0
    for candidate in candidates:
        # Only two distinct verified EMPTY_STOP failures unlock a third attempt.
        excluded = []
        unresolved = False
        recovery = False
        remove_reasoning = False
        provider_retry = False
        for attempt in range(3 if scene else 2):
            if scene and sent >= 3:
                break
            started = perf_counter()
            response = None
            data: dict = {}
            request_status = "ERROR"
            error_code = ""
            config = _request_config(candidate, stage, max_tokens, recovery=recovery)
            if remove_reasoning:
                config.pop("reasoning", None)
            payload = {
                "model": candidate,
                "messages": messages,
                "temperature": temperature,
                **config,
            }
            if _mimo_v26_pro(candidate):
                # Avoid the upstream implicated in reset/partial-completion
                # incidents. Let OpenRouter select among the remaining hosts;
                # use latency instead of throughput on the bounded retry.
                payload["provider"] = {
                    "ignore": ["primalabs"],
                    "sort": "latency" if provider_retry else "throughput",
                }
            if excluded:
                route = payload.setdefault("provider", {})
                route["ignore"] = list(dict.fromkeys(route.get("ignore", []) + excluded))
            # Snapshot this attempt before error handling sets flags for the next one.
            if not attempt:
                strategy = "INITIAL" if candidate == model else "FALLBACK_MODEL"
            else:
                changes = [name for name, active in (
                    ("EXCLUDE_EMPTY_STOP", bool(excluded)), ("SLUG_UNRESOLVED", unresolved),
                    ("PROVIDER_LATENCY", provider_retry), ("RECOVERY_CONFIG", recovery),
                    ("REMOVE_REASONING", remove_reasoning),
                ) if active]
                strategy = "+".join(changes) or "REPEAT"
            snapshot = {}
            if stage == "REDACTOR_SCENE":
                try:
                    snapshot = _scene_snapshot(payload)
                except (KeyError, AttributeError, TypeError, ValueError, RecursionError):
                    _LOG.warning("SCENE_REQUEST_SNAPSHOT_ERROR")
            estimate = request_estimate(messages, config["max_tokens"])
            if not can_request(estimate):
                event = make_usage_event(
                    model=candidate, call_type=stage, attempt=attempt + 1,
                    duration_ms=0, status="BUDGET_BLOCKED", http_status=None,
                    request_messages=messages, response=None,
                    error_code="INTERACTION_TOKEN_BUDGET", request_config=payload, retry_strategy=strategy,
                )
                record({**event, **snapshot})
                raise OpenRouterError("Orçamento de tokens da interação insuficiente para a próxima chamada.")
            try:
                sent += 1
                response = requests.post(
                    OPENROUTER_URL,
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                        "HTTP-Referer": "https://github.com/welnecker/mary_virtual",
                        "X-Title": "Mary Core 2",
                    },
                    json=payload,
                    timeout=90,
                )
                response.raise_for_status()
                try:
                    data = response.json()
                except ValueError as exc:
                    raise OpenRouterError(
                        f"OpenRouter retornou HTTP {response.status_code} com resposta não JSON."
                    ) from exc
                if not isinstance(data, dict):
                    raise OpenRouterError(
                        f"OpenRouter retornou formato inesperado (HTTP {response.status_code})."
                    )

                choices = data.get("choices")
                if not isinstance(choices, list) or not choices:
                    error = data.get("error")
                    detail = (
                        str(error.get("message") or error.get("code") or "erro sem mensagem")
                        if isinstance(error, dict)
                        else str(error or data.get("message") or "campo choices ausente")
                    )
                    raise OpenRouterError(
                        f"OpenRouter respondeu HTTP {response.status_code}, modelo {candidate}: {detail[:500]}"
                    )
                choice = choices[0] if isinstance(choices[0], dict) else {}
                message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
                content = _visible_text(message)
                finish_reason = choice.get("finish_reason")
                if scene and (message.get("refusal") or finish_reason == "content_filter"
                              or choice.get("native_finish_reason") == "content_filter"):
                    request_status = "INCOMPLETE_RESPONSE"
                    error_code = "STRUCTURED_REFUSAL" if message.get("refusal") else "CONTENT_FILTER"
                    raise OpenRouterError("Geração da cena interrompida: " + error_code)
                if finish_reason in _INCOMPLETE_FINISH_REASONS:
                    # HTTP 200 and nonempty text do NOT mean successful
                    # generation. A truncated partial line cannot be handed
                    # to the director, saved or displayed as Mary's speech.
                    request_status = "INCOMPLETE_RESPONSE"
                    error_code = "INCOMPLETE_FINISH_REASON"
                    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
                    details = usage.get("completion_tokens_details")
                    details = details if isinstance(details, dict) else {}
                    _LOG.warning(
                        "OPENROUTER_INCOMPLETE_RESPONSE model=%s stage=%s attempt=%s "
                        "finish_reason=%s text_chars=%s completion_tokens=%s "
                        "reasoning_tokens=%s provider=%s generation_id=%s",
                        candidate, stage, attempt + 1, finish_reason, len(content),
                        usage.get("completion_tokens"), details.get("reasoning_tokens"),
                        data.get("provider"), data.get("id"),
                    )
                    last_error = OpenRouterError(
                        f"OpenRouter retornou geração incompleta (HTTP {response.status_code}, "
                        f"modelo {candidate}, finish_reason={finish_reason}, "
                        f"texto_parcial={len(content)} caracteres)."
                    )
                    if attempt == 0:
                        if _mimo_v26_pro(candidate):
                            recovery = True
                            provider_retry = True
                        else:
                            recovery = _reasoning_exhausted(choice, data, config["max_tokens"])
                        continue
                    break
                if content:
                    request_status = "SUCCESS"
                    return content

                usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
                details = usage.get("completion_tokens_details")
                details = details if isinstance(details, dict) else {}
                exhaustion = _reasoning_exhausted(choice, data, config["max_tokens"])
                _LOG.warning(
                    "OPENROUTER_EMPTY_RESPONSE model=%s stage=%s attempt=%s "
                    "finish_reason=%s max_tokens=%s completion_tokens=%s "
                    "reasoning_tokens=%s reasoning_exhausted=%s reasoning_config=%s "
                    "provider=%s generation_id=%s duration_ms=%.1f",
                    candidate, stage, attempt + 1, choice.get("finish_reason"),
                    config["max_tokens"], usage.get("completion_tokens"),
                    details.get("reasoning_tokens"), exhaustion, config.get("reasoning"),
                    data.get("provider"), data.get("id"), (perf_counter() - started) * 1000,
                )
                request_status = "EMPTY_RESPONSE"
                error_code = "REASONING_EXHAUSTED" if exhaustion else "EMPTY_RESPONSE"
                last_error = OpenRouterError(
                    f"OpenRouter retornou resposta vazia (HTTP {response.status_code}, "
                    f"modelo {candidate}, finish_reason={choice.get('finish_reason')}, "
                    f"max_tokens={config['max_tokens']})."
                )
                if scene and finish_reason == "stop" and sent < 3:
                    slug = provider_slug(data.get("provider"), api_key)
                    if slug and slug not in excluded:
                        excluded.append(slug)
                    elif attempt == 0:
                        unresolved = True
                    if attempt == 0 or len(excluded) == 2:
                        continue
                    break
                if attempt == 0:
                    # For DeepSeek V4.1, cap thinking instead of increasing the
                    # total output budget. This also covers providers which ignore
                    # enabled=False while still reporting reasoning exhaustion.
                    # Bigger budget and lower effort if thinking ate the answer;
                    # a single ordinary retry for unexplained transient empties.
                    # Some MiMo providers omit reasoning token breakdowns. A
                    # length-truncated empty answer is enough to try the capped
                    # thinking configuration once, without repeating the same call.
                    recovery = exhaustion or (
                        _mimo_v26_pro(candidate) and choice.get("finish_reason") == "length"
                    )
                    if _mimo_v26_pro(candidate):
                        provider_retry = True
                    continue
                break
            except requests.HTTPError as exc:
                request_status = "HTTP_ERROR"
                error_code = "HTTP_ERROR"
                status = exc.response.status_code if exc.response is not None else "desconhecido"
                try:
                    error_data = exc.response.json() if exc.response is not None else {}
                    error = error_data.get("error", {}) if isinstance(error_data, dict) else {}
                    detail = error.get("message", "") if isinstance(error, dict) else str(error)
                except ValueError:
                    detail = ""
                last_error = OpenRouterError(
                    f"OpenRouter HTTP {status}, modelo {candidate}: "
                    f"{str(detail)[:500] or 'requisição rejeitada'}"
                )
                if _mimo_v26_pro(candidate) and status in (502, 503, 504) and attempt == 0:
                    provider_retry = True
                    recovery = False  # Keep the first-attempt reasoning configuration.
                    _LOG.warning(
                        "OPENROUTER_PROVIDER_RETRY model=%s stage=%s http_status=%s "
                        "next_provider_excludes=primalabs next_sort=latency",
                        candidate, stage, status,
                    )
                    continue
                # Unsupported reasoning options: retry once without that hint.
                # A normal HTTP 400 (wrong model ID, unavailable params, etc.)
                # must not trigger an expensive blind token-budget increase.
                if status == 400 and "reasoning" in config and attempt == 0:
                    # DeepSeek may reject disabling thinking; cap reasoning
                    # instead. Other providers retry without the unsupported hint.
                    if _deepseek_v41_flash(candidate):
                        recovery = True
                    else:
                        remove_reasoning = True
                        recovery = False
                    continue
                break
            except OpenRouterError as exc:
                if error_code in ("CONTENT_FILTER", "STRUCTURED_REFUSAL"):
                    raise
                error_code = type(exc).__name__
                last_error = exc
                break
            except Exception as exc:
                error_code = type(exc).__name__
                last_error = exc
                break
            finally:
                event = make_usage_event(
                    model=candidate, call_type=stage, attempt=attempt + 1,
                    duration_ms=(perf_counter() - started) * 1000,
                    status=request_status,
                    http_status=getattr(response, "status_code", None),
                    request_messages=messages, response=data, error_code=error_code,
                    request_config=payload, retry_strategy=strategy,
                )
                account_request(event, estimate)
                record({**event, **snapshot})

    raise OpenRouterError(f"Falha ao consultar OpenRouter: {last_error}")
