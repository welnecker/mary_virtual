"""Bounded staged validation for direct-script responses."""
from __future__ import annotations

import json
import os
import re

from openrouter_client import OpenRouterError
from output_filter import direct_output_issue, looks_like_action_narration, parse_mary_components, sanitize_mary_output, parse_mary_segments, render_mary_segments, trim_ordered_speech_tail
from token_usage import budget_status

MAX_NARRATIVE_CORRECTIONS = 2
MAX_TECHNICAL_DIRECTOR_RETRIES = 1
MAX_STAGNANT_CORRECTIONS = 1
_LABELS = {"action": "AÇÃO", "thought": "PENSAMENTO", "speech": "FALA"}


def _limit(name, default):
    return max(0, int(os.getenv(name, default)))


def _render(parts):
    return "\n\n".join(
        f"[{label}]\n{parts[channel]}"
        for channel, label in _LABELS.items() if parts[channel]
    )



def isolated_authorial_pending(feedback, action_guide):
    """Return only literal clauses of the current physical guide, never director prose."""
    if not isinstance(feedback, dict):
        return []
    pending = feedback.get("missing_authorial_actions", [])
    if not isinstance(pending, list):
        return []
    clauses = [clause.strip() for clause in re.split(r"[.!?;\n]+", str(action_guide or ""))
               if clause.strip()]
    return [clause for clause in clauses if clause in pending]


def validate_and_repair(original, *, validate, correct, audit, thought_disabled=False, speech_required=False, trim_speech=None, ordered=False, isolated_correct=None):
    """Return the approved raw candidate and evaluation, or raise before publication."""
    raw = original
    targets = set()
    checked = set()
    technical_retries = 0
    stalled = 0
    previous = None
    best_raw = original
    best_score = -1
    patch_issue = ""
    corrections = _limit("MAX_NARRATIVE_CORRECTIONS", MAX_NARRATIVE_CORRECTIONS)
    for attempt in range(corrections + 1):
        if ordered and thought_disabled:
            raw = render_mary_segments((c, t) for c, t in parse_mary_segments(raw) if c != "thought")
        parts = parse_mary_components(raw)
        if thought_disabled:
            parts["thought"] = ""
        speech = sanitize_mary_output(parts["speech"])
        invalid_patch = bool(patch_issue)
        issue = patch_issue or direct_output_issue(raw)
        patch_issue = ""
        if not issue and (looks_like_action_narration(parts["speech"]) or (speech_required and not speech)):
            targets, issue = {"speech"}, "Produza fala verbal limpa."
        elif issue and not invalid_patch:
            targets = set(_LABELS) - ({"thought"} if thought_disabled else set())
        elif not issue and not (speech or parts["action"] or parts["thought"]):
            targets, issue = set(_LABELS) - ({"thought"} if thought_disabled else set()), "Falta conteúdo narrativo válido."

        if not issue and trim_speech is not None:
            trimmed = trim_speech(parts["speech"])
            if trimmed != parts["speech"]:
                parts["speech"] = trimmed
                raw = trim_ordered_speech_tail(raw, trimmed) if ordered and isolated_correct is None else _render(parts)
                parts = parse_mary_components(raw)
                speech = sanitize_mary_output(parts["speech"])
                audit("LOCAL_TAIL_TRIMMED", attempt, raw, {
                    "missing": "Participação verbal excedente ao final removida localmente; restante ainda sujeito ao Diretor."
                }, {"speech"})
        key = render_mary_segments(parse_mary_segments(raw)) if ordered else (parts["action"], speech, parts["thought"])

        if issue:
            if not invalid_patch:
                audit("LOCAL_REJECTED", attempt, raw, {"missing": issue}, targets)
        elif key in checked:
            stalled += 1
            issue = "Correção repetiu uma candidata já avaliada."
            audit("STAGNANT", attempt, raw, {"missing": issue}, targets)
            if stalled >= _limit("MAX_STAGNANT_CORRECTIONS", MAX_STAGNANT_CORRECTIONS):
                break
        else:
            checked.add(key)
            if ordered:
                parts["ordered_narrative"] = render_mary_segments(parse_mary_segments(raw))
            try:
                result = validate(parts, speech, previous=previous)
            except OpenRouterError as exc:
                audit("STOPPED", attempt, best_raw, {"missing": str(exc)}, targets)
                raise
            while result.get("technical_issue") or result.get("parse_error"):
                issue = result.get("technical_issue") or result["parse_error"]
                audit("DIRECTOR_TECHNICAL", attempt, raw, result, set())
                if technical_retries >= _limit("MAX_TECHNICAL_DIRECTOR_RETRIES", MAX_TECHNICAL_DIRECTOR_RETRIES):
                    raise OpenRouterError("Falha técnica do Diretor: " + issue)
                technical_retries += 1
                try:
                    options = {"technical_feedback": issue}
                    if result.get("scoped_review") and not result.get("parse_error"):
                        options["technical_report"] = result.get("parsed_response")
                    result = validate(parts, speech, previous=previous, **options)
                except OpenRouterError as exc:
                    audit("STOPPED", attempt, best_raw, {"missing": str(exc)}, targets)
                    raise
            targets = set(result.get("failed_components") or ())
            status = "LOCAL_REJECTED" if result.get("local") else "REJECTED"
            if result.get("fulfilled"):
                status = "APPROVED"
            audit(status, attempt, raw, result, targets)
            if result.get("fulfilled"):
                return raw, result
            if not result.get("local"):
                previous = ({**parts, "speech": speech}, result)
                score = len(_LABELS) - len(targets)
                if score > best_score:
                    best_raw, best_score = raw, score
            targets = targets or {"action", "speech"}
            if thought_disabled:
                targets.discard("thought")
            issue = result.get("missing") or result.get("reason") or "Objetivo autoral incompleto."

        if attempt == corrections or not targets:
            break
        feedback = {"pendência": issue}
        if previous is not None and "action" in targets:
            evaluations = previous[1].get("scene_completion", {}).get("authored_action_evaluations", [])
            feedback["missing_authorial_actions"] = [
                item["action"] for item in evaluations
                if isinstance(item, dict) and item.get("fulfilled") is False and item.get("action")
            ]
        if previous is not None:
            feedback.update({
                key: previous[1][key] for key in (
                    "conversation_consistency", "naturalness", "thought_alignment",
                    "hard_contradiction", "revelation_violation",
                ) if key in previous[1]
            })
        labels = ", ".join(f"[{_LABELS[channel]}]" for channel in _LABELS if channel in targets)
        prompt = (
            f"Corrija apenas {labels} da resposta anterior e devolva somente esses blocos. "
            "Preserve os fatos, a sequência autoral e o interlocutor e não antecipe a próxima linha. "
            "Inclua o bloco inteiro de cada canal solicitado. Diagnóstico: "
            + json.dumps(feedback, ensure_ascii=False)
        )
        if isolated_correct is not None:
            prompt = json.dumps(feedback, ensure_ascii=False)
        elif ordered:
            prompt = (f"Corrija somente {labels}, mas devolva a narrativa COMPLETA com todos os marcadores "
                      "intercalados na ordem causal. Preserve literalmente os canais não solicitados; "
                      "ações excedentes podem ser removidas. Não execute intenções futuras. Diagnóstico: "
                      + json.dumps(feedback, ensure_ascii=False))
        try:
            replacement = isolated_correct(raw, targets, prompt) if isolated_correct is not None else correct(raw, prompt)
        except OpenRouterError as exc:
            audit("STOPPED", attempt, best_raw, {"missing": str(exc)}, targets)
            raise
        patch_issue = direct_output_issue(replacement)
        if patch_issue:
            audit("LOCAL_REJECTED", attempt + 1, replacement, {"missing": patch_issue}, targets)
            stalled += 1
            if stalled >= _limit("MAX_STAGNANT_CORRECTIONS", MAX_STAGNANT_CORRECTIONS):
                issue = patch_issue
                break
            continue
        updates = parse_mary_components(replacement)
        if isolated_correct is not None:
            # Isolated callbacks return a full canonical candidate. They may erase excess actions.
            if any(updates[c] != parts[c] for c in _LABELS if c not in targets):
                patch_issue = "Correção isolada alterou canal não solicitado."
                continue
            raw = _render(updates)
            continue
        if ordered:
            if any(updates[c] != parts[c] for c in _LABELS if c not in targets):
                patch_issue = "Correção alterou canal não solicitado; preserve seu conteúdo literal e a sequência."
                audit("LOCAL_REJECTED", attempt + 1, replacement, {"missing": patch_issue}, targets)
                continue
            raw = render_mary_segments(parse_mary_segments(replacement))
            continue
        # Empty/missing channels in a patch cannot erase the previous response.
        # Only supplied target channels are copied into the candidate.
        raw = _render({
            channel: updates[channel] if channel in targets and updates[channel] else text
            for channel, text in parts.items()
        })

    audit("STOPPED", attempt, best_raw, {"missing": issue, **budget_status()}, targets)
    raise OpenRouterError("Linha não aprovada: " + issue)
