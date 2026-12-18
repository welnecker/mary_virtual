from __future__ import annotations

import json
from itertools import groupby
import re
import time

from openrouter_client import chat
from director_retry import channel_review, evidence_review, ordered_speech_fragments
from direct_script import (
    authored_dialogue_speakers, required_dialogue_speakers, authored_dialogue_moves,
    normalize_dialogue_name, is_automatic_direct_row,
)


def _clean(value) -> str:
    return str(value or "").strip()


def _normalize_evidence_text(value: str) -> str:
    """Ignore Markdown around speaker labels without weakening factual evidence.

    'Silvia:' and '**Silvia:**' are the same spoken label, while the
    words, punctuation, and evidence source remain otherwise unchanged.
    """
    normalized = _clean(value)
    # Supports **Silvia:** and **Silvia**: without removing emphasis from prose.
    normalized = re.sub(r"\*\*([^*\n]{1,80}:)\*\*", r"\1", normalized)
    normalized = re.sub(r"\*\*([^*\n]{1,80})\*\*:", r"\1:", normalized)
    return re.sub(r"\s+", " ", normalized).strip().casefold()


def _evidence_source(evidence: str, entries: list[tuple[str, str]]) -> str:
    """Atribui uma citação à saída real, nunca à memória ou à fala-guia.

    Citações contínuas são preferidas. Se o Diretor abreviar com reticências,
    cada fragmento precisa existir literalmente e na MESMA ORDEM da mesma
    entrada. Uma paráfrase não é uma citação verificável.
    """
    needle = _normalize_evidence_text(evidence)
    if not needle:
        return ""
    for source, content in entries:
        if needle in _normalize_evidence_text(content):
            return source

    # A slash inserted by the Director between named turns is presentation,
    # not dialogue. Require actual line boundaries, contiguous literal text
    # and the same source; never remove slashes from arbitrary prose.
    speaker_word = r"[^\W\d_]+(?:[-’'][^\W\d_]+)*"
    separator = rf"[ \t]+/[ \t]+(?=(?:\*\*)?{speaker_word}(?:[ \t]+{speaker_word})*(?:\*\*)?[ \t]*:)"
    segments = re.split(separator, _clean(evidence))
    if len(segments) > 1:
        normalized_segments = [_normalize_evidence_text(part) for part in segments]
        if all(normalized_segments):
            pattern = r"\n+".join(
                r"[ \n]+".join(re.escape(word) for word in part.split(" "))
                for part in normalized_segments
            )
            for source, content in entries:
                lines = "\n".join(
                    _normalize_evidence_text(line)
                    for line in _clean(content).splitlines()
                    if line.strip()
                )
                if re.search(pattern, lines):
                    return source
        # Do not let ellipsis matching bypass an invalid dialogue sequence.
        return ""

    if not re.search(r"\.\.\.|…|\(\.\.\.\)|\[…\]", evidence):
        return ""
    fragments = [
        _normalize_evidence_text(part).strip(" .,!?:;()[]{}-—")
        for part in re.split(r"(?:\.\.\.|…|\(\.\.\.\)|\[…\])", evidence)
    ]
    # Fragmentos curtos não podem ser ignorados para completar uma citação.
    if len(fragments) < 2 or any(len(part) < 8 for part in fragments):
        return ""
    for source, content in entries:
        haystack = _normalize_evidence_text(content)
        offset = 0
        for fragment in fragments:
            pos = haystack.find(fragment, offset)
            if pos < 0:
                break
            offset = pos + len(fragment)
        else:
            return source
    return ""


# Somente ações concretas atribuídas a Mary na linha atual são obrigações
# físicas. Estado, intenção, pensamentos e ações de terceiros são contexto.
_AUTHORED_ACTION_VERBS = (
    r"(?:se\s+)?(?:ajeita|ajusta|levanta|senta|aproxima|afasta|vira|deita|"
    r"ergue|abaixa|inclina|caminha|anda|entra|sai|abre|fecha|pega|"
    r"segura|toca|beija|abraça|move|junta|tira|coloca|entrega|"
    r"estende|aponta|avança|avista|observa|encosta|puxa|empurra|"
    r"atravessa|corre|estica|acena|olha|alcança|desliza|"
    r"mostra|trava|destrava|solta|apoia|passa)"
)
_AUTHORIAL_ACTION_PATTERN = re.compile(
    rf"^(?:mary|ela)\s+(?:(?:deve|precisa|vai|irá)\s+)?"
    rf"{_AUTHORED_ACTION_VERBS}\b", flags=re.I
)
_AUTHORIAL_INFINITIVE_PATTERN = re.compile(
    r"^(?:mary|ela)\s+(?:deve|precisa|vai|irá)\s+"
    r"(?:se\s+)?(?:aproximar|levantar|sentar|abrir|fechar|entrar|sair|"
    r"beijar|abraçar|pegar|segurar|mover|andar|ir|subir|deitar|"
    r"juntar|tirar|colocar|entregar|caminhar|tocar|estender|apontar|"
    r"avançar|avistar|olhar|observar|acenar)\b", flags=re.I
)
_AUTHORIAL_CONDITIONAL_PATTERN = re.compile(
    r"^(?:se|caso|quando|talvez|opcionalmente|pode|poderá|poderia)\b"
    r"|\b(?:mary|ela)\s+(?:pode|poderá|poderia|talvez)\b"
    r"|\b(?:se|caso)\s+(?:silvia|o usuário|a pessoa|o rapaz|o homem)\b",
    flags=re.I,
)


def _authored_physical_actions(action_guide: str) -> list[str]:
    """Extrai movimentos afirmativos de Mary sem promover falas ou condições.

    Pronome 'ela' só é atribuído a Mary quando a última mulher nomeada
    como sujeito nas cláusulas anteriores foi Mary. Não sequestra ação
    de Silvia nem exige [AÇÃO] para um simples pedido verbal.
    """
    actions = []
    last_actor = ""
    for clause in re.split(r"[.!?;\n]+", _clean(action_guide)):
        clause = clause.strip(" \t,—–-")
        if not clause:
            continue
        explicit_actor = re.match(r"^(Mary|Silvia)\b", clause, flags=re.I)
        if explicit_actor:
            last_actor = explicit_actor.group(1).casefold()
        actor_is_mary = (
            clause.casefold().startswith("mary ")
            or (clause.casefold().startswith("ela ") and last_actor == "mary")
        )
        if not actor_is_mary or _AUTHORIAL_CONDITIONAL_PATTERN.search(clause):
            continue
        if _AUTHORIAL_ACTION_PATTERN.match(clause) or _AUTHORIAL_INFINITIVE_PATTERN.match(clause):
            actions.append(clause)
    return actions


def _explicit_physical_requirement(*, speech_guide: str, action_guide: str) -> bool:
    """Reconhece ação afirmativa na DESCRIÇÃO-GUIA e comandos físicos literais.

    A FALA-GUIA continua governando atos verbais; não se exige um movimento
    físico pelo simples fato de Mary fazer uma pergunta ou convite.
    """
    if _authored_physical_actions(action_guide):
        return True
    for clause in re.split(r"[.!?;\n]+", _clean(speech_guide)):
        clause = clause.strip()
        if _AUTHORIAL_CONDITIONAL_PATTERN.search(clause):
            continue
        if re.search(
            r"\bmary\s+(?:deve|precisa|obrigatoriamente)\s+"
            r"(?:se\s+)?(?:aproximar|levantar|sentar|abrir|fechar|entrar|sair|"
            r"beijar|abraçar|pegar|segurar|mover|andar|ir|subir|deitar|"
            r"juntar|tirar|colocar|entregar|caminhar|tocar)\b",
            clause, flags=re.I,
        ):
            return True
    return False


def _guide_objective_is_optional(objective: str, speech_guide: str) -> bool:
    """Separate opportunities/style from required acts without weakening safety gates.

    This is deliberately conservative: unqualified, concrete obligations
    remain mandatory. A secondary character's optional contribution never
    blocks Mary's turn or forces the character to repeat a line.
    """
    obj = _clean(objective).casefold()
    guide = _clean(speech_guide).casefold()
    if not obj:
        return True

    # Personagens secundários indicados por rótulos autorais de fala
    # (SILVIA:, RICARDO:, etc.) são oportunidades, salvo obrigação explícita.
    secondary_labels = [
        label.casefold() for label in re.findall(
            r"(?m)^([A-ZÀ-Ý][A-ZÀ-Ý]{1,39}):", speech_guide or ""
        ) if label.casefold() != "mary"
    ]
    explicit = any(re.search(
        rf"\b{re.escape(label)}\s*:\s*(?:deve|precisa|obrigatoriamente|é obrigatório)",
        guide,
    ) for label in secondary_labels)
    mary_must_act = bool(re.search(
        r"\bmary\s*:\s*(?:deve|precisa|obrigatoriamente|é obrigatório)",
        guide,
    ))
    if secondary_labels and not explicit and not mary_must_act and not re.search(
        r"\b(?:deve|precisa|obrigatóri[oa]|obrigatoriamente)\b", obj
    ):
        # O vínculo Mary<->personagem secundário não deve prender a linha.
        # A obrigação conversacional atual e as verificações factuais permanecem.
        return True

    optional_prefix = (
        "se ", "caso ", "quando ", "pode ", "poderá ", "poderia ",
        "se fizer sentido", "se a conversa", "se houver",
        "evitar ", "não ", "sem ", "preferir ", "manter ",
        "permitir ", "podendo ", "com naturalidade",
    )
    if obj.startswith(optional_prefix):
        return True

    optional_patterns = (
        r"\b(?:pode|poderá|poderia|podendo|talvez|opcional|se couber)\b",
        r"\bse (?:a conversa|houver|surgir|fizer sentido|for pertinente)\b",
        r"\b(?:sem exigir|sem forçar|evitar|não repetir|não transformar)\b",
    )
    if any(re.search(p, obj) for p in optional_patterns):
        return True

    # Guias mistos: a primeira frase pode ser obrigatória, enquanto a
    # sugestão após "Se fizer sentido..." é opcional mesmo que o Diretor
    # a reformule como um imperativo isolado.
    if not re.search(r"\b(?:deve|precisa|obrigatóri[oa]|obrigatoriamente)\b", obj):
        objective_terms = set(re.findall(r"[a-zà-ÿ]{5,}", obj))
        for clause in re.split(r"[.!?;\n]+", guide):
            if re.match(r"\s*(?:se |caso |quando |pode |poderá |poderia )", clause):
                conditional_terms = set(re.findall(r"[a-zà-ÿ]{5,}", clause))
                shared = objective_terms & conditional_terms
                if len(shared) >= 2 or (len(objective_terms) == 1 and shared):
                    return True

    # A qualified guide can be paraphrased as a bare imperative by the LLM.
    # Keep its conditional meaning rather than promoting it into an order.
    # A guide beginning with a conditional is optional as a whole, even
    # if the Director paraphrases that opportunity as a bare command.
    if guide.startswith(("se ", "caso ", "quando ", "pode ", "poderá ", "poderia ")):
        if not re.search(r"\b(?:deve|precisa|obrigatóri[oa]|obrigatoriamente)\b", obj):
            return True
    return False


def _required_secondary_speakers(speech_guide: str) -> list[str]:
    """Compatibilidade do nome interno: todas as participações, inclusive repetidas."""
    return authored_dialogue_speakers(speech_guide)


def _spoken_sequence(text: str) -> list[str]:
    """Extrai rótulos de falas não vazias; ignora outros canais."""
    word = r"[^\W\d_]+(?:[-’'][^\W\d_]+)*"
    label = re.compile(rf"^[ \t]*(?:[—–-][ \t]*)?({word}(?:[ \t]+{word})*)[ \t]*:[ \t]*(.*)$")
    channel = "fala"
    result = []
    for line in _clean(text).splitlines():
        line = line.replace("**", "").strip()
        marker = re.match(r"^\[(FALA|AÇÃO|ACAO|PENSAMENTO)\][ \t]*", line, re.I)
        if marker:
            channel = marker.group(1).casefold()
            line = line[marker.end():]
        if channel != "fala":
            continue
        match = label.match(line)
        if match and match.group(2).strip():
            result.append(" ".join(match.group(1).split()))
    return result


def _spoken_moves(text: str) -> list[dict]:
    """Retém cada fala e suas continuações, sem unir participações repetidas."""
    word = r"[^\W\d_]+(?:[-’'][^\W\d_]+)*"
    label = re.compile(rf"^[ \t]*(?:[—–-][ \t]*)?({word}(?:[ \t]+{word})*)[ \t]*:[ \t]*(.*)$")
    channel = "fala"
    moves = []
    current = None
    for original in _clean(text).splitlines():
        line = original.replace("**", "").strip()
        marker = re.match(r"^\[(FALA|AÇÃO|ACAO|PENSAMENTO)\][ \t]*", line, re.I)
        if marker:
            channel = marker.group(1).casefold()
            line = line[marker.end():]
            current = None
        if channel != "fala":
            continue
        match = label.match(line)
        if match and match.group(2).strip():
            current = {"speaker": " ".join(match.group(1).split()), "text": line}
            moves.append(current)
        elif line and current is not None:
            current["text"] += "\n" + line
    return moves


def normalize_authorial_speech(row: dict, speech: str) -> str:
    """Remove rótulos redundantes apenas com pareamento único entre grupos."""
    if not row.get("_authorial_choices") or not is_automatic_direct_row(row):
        return speech
    expected = [normalize_dialogue_name(name)
                for name in authored_dialogue_speakers(row.get("speech_guide", ""))]
    if not expected:
        return speech
    lines = speech.splitlines(keepends=True)
    groups = []
    for i, line in enumerate(lines):
        if re.match(r"^\s*\[", line):
            return speech
        moves = _spoken_moves(line)
        if not moves:
            if line.strip() and not groups:
                return speech
            continue
        name = normalize_dialogue_name(moves[0]["speaker"])
        if not groups or groups[-1][0] != name:
            groups.append((name, []))
        groups[-1][1].append(i)

    guide_groups = [(key, len(list(run))) for key, run in groupby(expected)]
    if len(groups) != len(guide_groups):
        return speech
    changed = False
    for (name, positions), (speaker, count) in zip(groups, guide_groups):
        if name != speaker or (count > 1 and len(positions) != count):
            # Duas falas autorais seguidas do mesmo personagem têm fronteira ambígua.
            return speech
        if count == 1:
            for i in positions[1:]:
                prefix, body = lines[i].split(":", 1)
                if prefix.count("**") % 2:
                    if not body.startswith("**"):
                        return speech
                    body = body[2:]
                lines[i] = body.lstrip(" \t")
                changed = True
    if not changed:
        return speech
    result = "".join(lines)
    # Uma continuação como "Outro Nome: ..." não pode criar um novo interlocutor.
    if [normalize_dialogue_name(s) for s in _spoken_sequence(result)] != expected:
        return speech
    return result


def trim_authorial_speech_tail(row: dict, speech: str) -> str:
    """Remove só um excedente final nominal inequívoco; não reescreve falas."""
    if not row.get("_authorial_choices") or not is_automatic_direct_row(row):
        return speech
    expected = [normalize_dialogue_name(move["speaker"])
                for move in authored_dialogue_moves(row.get("speech_guide", ""))]
    if not expected:
        return speech
    lines = speech.splitlines(keepends=True)
    starts, names = [], []
    for index, line in enumerate(lines):
        # The same parser used by the director, without modifying source text.
        if re.match(r"^\s*\[(?:FALA|AÇÃO|ACAO|PENSAMENTO)\]", line, re.I):
            return speech
        moves = _spoken_moves(line)
        if moves:
            starts.append(index)
            names.append(normalize_dialogue_name(moves[0]["speaker"]))
        elif not starts and line.strip():
            return speech
    if len(names) <= len(expected) or names[:len(expected)] != expected:
        return speech
    # Nunca corte a continuação da última fala ou uma participação desconhecida.
    if names[len(expected)] == expected[-1] or any(name not in expected for name in names):
        return speech
    # Verify the full parser agrees with the raw line boundaries.
    if names != [normalize_dialogue_name(move["speaker"]) for move in _spoken_moves(speech)]:
        return speech
    return "".join(lines[:starts[len(expected)]]).rstrip()


def previous_published_segment(records: list[dict], chapter_instance_id: str,
                               *, allowed_orders: set[int] | None = None) -> str:
    """Última interação publicada do percurso ativo; nunca evidência atual.

    For authorial memory the cursor's completed orders exclude skipped alternatives.
    Older callers without a route filter retain the original behavior.
    """
    if not chapter_instance_id:
        return ""
    for record in reversed(records):
        if str(record.get("chapter_instance_id") or "") != str(chapter_instance_id):
            continue
        if allowed_orders is not None:
            try:
                order = int(record.get("image_order") or 0)
            except (TypeError, ValueError):
                continue
            if order not in allowed_orders:
                continue
        speech = _clean(record.get("mary_text"))
        action = _clean(record.get("mary_action"))
        if speech or action:
            return "\n".join(filter(None, (
                "Ação: " + action if action else "",
                "Falas:\n" + speech if speech else "",
            )))
    return ""


def _temporal_contract_example(positional: bool, ordered: bool = False) -> str:
    if not positional:
        return ""
    return '"causalidade_temporal":' + json.dumps({
        "thought": {"ok": True, "problema": "", "trecho": ""},
        "speech": {"ok": True, "problema": "", "trecho": ""},
        **({"action": {"ok": True, "problema": "", "trecho": ""}} if ordered else {}),
    }, ensure_ascii=False, separators=(",", ":")) + ","


def _check_temporal_report(positional: bool, report, thought: str, speech: str, action: str = "", ordered: bool = False) -> tuple[dict, list[str]]:
    """Parecer independente sobre antecipação; nunca transforma emoção em causalidade."""
    if not positional:
        return {}, []
    result, technical = {}, []
    for channel, content in (("thought", thought), ("speech", speech), *((("action", action),) if ordered else ())):
        if not _clean(content):
            result[channel] = {"ok": True, "issue": "", "excerpt": ""}
            continue
        item = report.get(channel) if isinstance(report, dict) else None
        if not isinstance(item, dict) or not isinstance(item.get("ok"), bool):
            technical.append(f"Campo obrigatório inválido: causalidade_temporal.{channel}.ok")
            result[channel] = {"ok": False, "issue": "Parecer temporal ausente.", "excerpt": ""}
            continue
        issue, excerpt = _clean(item.get("problema")), _clean(item.get("trecho"))
        if not item["ok"] and (not issue or not excerpt or
                _normalize_evidence_text(excerpt) not in _normalize_evidence_text(content)):
            technical.append(f"Evidência de antecipação inválida: causalidade_temporal.{channel}")
        result[channel] = {"ok": item["ok"], "issue": issue, "excerpt": excerpt}
    return result, technical


def _objective_contract_example(positional: bool, expected_moves: list[dict]) -> str:
    """A single objective schema matching the active validator."""
    if positional:
        items = [
            {"id": move["id"], "cumprida": True, "motivo": "", "evidencia": ""}
            for move in expected_moves
        ]
    else:
        items = [{"objetivo": "", "alcancado": True, "fonte": "USUÁRIO", "evidencia": ""}]
    return '"objetivos_guia":' + json.dumps(items, ensure_ascii=False, separators=(",", ":")) + ","


def _normalize_positional_evidence(value: str) -> str:
    """Equivalências superficiais controladas, apenas para falas posicionais."""
    value = _normalize_evidence_text(value)
    return re.sub(r"\b(?:pra|para)\b", "para", value)


def _check_positional_moves(expected: list[dict], actual: list[dict], reports) -> tuple[list[dict], list[str]]:
    """Confere identidade e evidência dentro do movimento correspondente."""
    normalized, technical = [], []
    if not isinstance(reports, list) or len(reports) != len(expected):
        return [], ["Parecer de movimentos verbais ausente ou incompleto"]
    for i, (guide, spoken, report) in enumerate(zip(expected, actual, reports)):
        if not isinstance(report, dict) or report.get("id") != guide["id"] or not isinstance(report.get("cumprida"), bool):
            technical.append(f"Parecer inválido para {guide['id']}")
            continue
        evidence = _clean(report.get("evidencia"))
        # Check only the actual block at this position, never another turn.
        literal = bool(evidence and _normalize_evidence_text(evidence) in _normalize_evidence_text(spoken["text"]))
        normalized_evidence = _normalize_positional_evidence(evidence)
        valid = bool(normalized_evidence and normalized_evidence in _normalize_positional_evidence(spoken["text"]))
        if not valid and ordered_speech_fragments(report.get("evidencia"), spoken["text"]):
            # Keep the complete original turn as evidence in the normalized report.
            valid = True
        fulfilled = report["cumprida"] and valid
        reason = _clean(report.get("motivo"))
        if report["cumprida"] and not valid:
            reason = "Evidência não pertence à participação correspondente."
            technical.append(f"Evidência inválida para {guide['id']}: copie literalmente a fala pareada, sem paráfrase.")
        # If the director normalized colloquial spelling, retain the original
        # actual block as grounded evidence instead of publishing its altered quote.
        grounded_evidence = (evidence if literal else spoken["text"]) if valid else ""
        normalized.append({"requirement": f"{guide['id']} {guide['speaker']}: {guide['direction']}",
                           "optional": False, "found": fulfilled, "source": "MARY" if valid else "",
                           "claimed_source": "MARY", "evidence": grounded_evidence,
                           "invalid_guide_evidence": False, "reason": reason})
    return normalized, technical


def _spoken_by_character(text: str, character: str) -> bool:
    return normalize_dialogue_name(character) in [normalize_dialogue_name(name) for name in _spoken_sequence(text)]


def _validate_dialogue_sequence(required: list[str], text: str, *,
                                automatic: bool, user_character: str = "") -> dict:
    """Confere a ordem relativa e cada ocorrência, sem consultar o LLM."""
    actual = _spoken_sequence(text)
    keys = [normalize_dialogue_name(name) for name in actual]
    expected = [normalize_dialogue_name(name) for name in required]
    remaining = list(keys)
    missing = []
    for name, key in zip(required, expected):
        if key in remaining:
            remaining.remove(key)
        else:
            missing.append(name)
    pos = 0
    for key in keys:
        if pos < len(expected) and key == expected[pos]:
            pos += 1
    user_key = normalize_dialogue_name(user_character)
    forbidden = bool(user_key and user_key in keys and (not automatic or user_key not in expected))
    return {"required": required, "actual": actual, "missing": missing,
            "order_ok": pos == len(expected), "forbidden_user_speech": forbidden,
            "ok": pos == len(expected) and not forbidden}


def validate_direct_semantic_turn(
    *,
    api_key: str,
    model: str,
    fallback_model: str | None,
    row: dict,
    interpretation: dict,
    mary_text: str,
    mary_thought: str = "",
    mary_action: str = "",
    user_text: str = "",
    user_scene_direction: str = "",
    line_dialogue: list[dict] | None = None,
    user_character: str = "",
    previous=None,
    technical_feedback: str = "",
    technical_report=None,
    previous_published: str = "",
    ordered_narrative: str = "",
) -> dict:
    """Valida em uma só chamada: finalidade da linha + consistência factual dura."""
    obligation = interpretation.get("user_obligation", {}) if isinstance(interpretation, dict) else {}
    if not isinstance(obligation, dict):
        obligation = {}
    obligation_exists = bool(obligation.get("exists", False))
    obligation_text = _clean(obligation.get("requirement"))
    speech_guide = _clean(row.get("speech_guide"))
    thought_guide = _clean(row.get("thought_guide"))
    automatic_row = is_automatic_direct_row(row)
    authored_speakers = authored_dialogue_speakers(speech_guide)
    user_character = _clean(user_character) or _clean(row.get("user_character"))
    interpret_match = re.fullmatch(r"interpretar(?:\s*:\s*(.*))?", speech_guide, flags=re.I | re.S)
    interpret_mode = bool(interpret_match)
    interpret_direction = (interpret_match.group(1) or "").strip() if interpret_match else ""
    required_secondary_speakers = required_dialogue_speakers(
        speech_guide, automatic=automatic_row, user_character=user_character,
    )
    dialogue_validation = _validate_dialogue_sequence(
        required_secondary_speakers, mary_text,
        automatic=automatic_row, user_character=user_character,
    )
    # Main-sheet authorial mode: position, not just relative speaker order.
    positional = bool(row.get("_authorial_choices") and automatic_row and authored_speakers)
    expected_moves = authored_dialogue_moves(speech_guide) if positional else []
    actual_moves = _spoken_moves(mary_text) if positional else []
    if positional:
        dialogue_validation["ok"] = (
            dialogue_validation["ok"] and
            [normalize_dialogue_name(item["speaker"]) for item in actual_moves] ==
            [normalize_dialogue_name(item["speaker"]) for item in expected_moves]
        )
        dialogue_validation["order_ok"] = dialogue_validation["ok"]
    dialogue_turns = [line.strip() for line in _clean(mary_text).splitlines()
                      if re.match(r"^\s*[—–-]\s+", line)]
    speaker_format_invalid = len(dialogue_turns) >= 2 and any(
        not _spoken_sequence(line) for line in dialogue_turns
    )
    if not dialogue_validation["ok"] or speaker_format_invalid:
        issues = []
        if speaker_format_invalid:
            issues.append("Identifique nominalmente cada fala, preservando seu texto e a ordem.")
        if dialogue_validation["missing"]:
            issues.append("Participações ausentes: " + ", ".join(dialogue_validation["missing"]))
        elif not dialogue_validation["order_ok"]:
            issues.append("Sequência verbal autoral incorreta. Recebida: " +
                          " → ".join(dialogue_validation["actual"]) + ".")
        if positional:
            issues.append("Cada movimento deve ocupar sua posição, sem fundir, acrescentar ou deslocar participações. " +
                          " | ".join(f"{item['id']} {item['speaker']}: {item['direction']}" for item in expected_moves))
        if dialogue_validation["forbidden_user_speech"]:
            issues.append("Fala não autorizada do personagem do usuário.")
        return {
            "fulfilled": False, "local": True,
            "failed_components": ["speech"],
            "missing": " ".join(issues) + " Ordem esperada: " + " → ".join(required_secondary_speakers),
            "scene_completion": {"dialogue_sequence": dialogue_validation,
                                 "missing_secondary_speakers": dialogue_validation["missing"]},
        }

    reusable = {}
    if previous:
        old_parts, old_result = previous
        old_json = old_result.get("parsed_response", {})
        if old_parts["speech"] == mary_text and old_parts["action"] == mary_action:
            old_actions = old_result.get("scene_completion", {}).get("authored_action_evaluations", [])
            if old_actions and all(item["fulfilled"] for item in old_actions):
                reusable["acoes_autorais"] = old_json["acoes_autorais"]
        if not positional and old_parts["speech"] == mary_text and old_result.get("objectives_fulfilled"):
            old_objectives = old_result.get("elements", [])
            if old_objectives and all(
                item["optional"] or item["source"] in {"MARY", "USUÁRIO"}
                for item in old_objectives
            ):
                reusable["objetivos_guia"] = old_json["objetivos_guia"]
    authored_actions = _authored_physical_actions(_clean(row.get("action_guide")))
    if automatic_row and ordered_narrative:
        # Treat each authorial sentence as a scene obligation, independent of actor name.
        # Conditional/optional sentences remain opportunities, not mandatory actions.
        authored_actions = [clause.strip() for clause in re.split(r"[.!?;\n]+", _clean(row.get("action_guide")))
                            if clause.strip() and not _AUTHORIAL_CONDITIONAL_PATTERN.search(clause.strip())
                            and not re.search(r"\b(?:pode|podem|poderá|poderão|poderia|poderiam|talvez)\b", clause, re.I)]
    explicit_physical_required = _explicit_physical_requirement(
        speech_guide=interpret_direction if interpret_mode else speech_guide,
        action_guide=_clean(row.get("action_guide")),
    )
    explicit_physical_required = explicit_physical_required or bool(authored_actions)
    revelation_policy = _clean(row.get("revelation_policy"))

    recent_user_facts = interpretation.get("recent_user_facts", []) if isinstance(interpretation, dict) else []
    if not isinstance(recent_user_facts, list):
        recent_user_facts = []
    grounded_recent_facts = [
        _clean(value) for value in recent_user_facts if _clean(value)
    ][-16:]

    history: list[str] = []
    conversation_entries: list[tuple[str, str]] = [
        ("USUÁRIO", value) for value in grounded_recent_facts
    ]
    for message in (line_dialogue or [])[-10:]:
        if not isinstance(message, dict):
            continue
        role = _clean(message.get("role")).lower()
        content = _clean(message.get("content"))
        if not content:
            continue
        source = "MARY" if role == "assistant" else "USUÁRIO"
        conversation_entries.append((source, content))
        history.append(source + ": " + content)
    if _clean(user_scene_direction):
        conversation_entries.append(("USUÁRIO", _clean(user_scene_direction)))
    if _clean(user_text):
        conversation_entries.append(("USUÁRIO", _clean(user_text)))
    if _clean(mary_text):
        conversation_entries.append(("MARY", _clean(mary_text)))
    if _clean(mary_action):
        conversation_entries.append(("MARY_ACAO", _clean(mary_action)))
    if _clean(mary_thought):
        conversation_entries.append(("MARY_PENSAMENTO", _clean(mary_thought)))
    conversation = "\n".join(history) or "(sem histórico da linha)"

    authoritative = (
        "\n\n".join(
            label + "\n" + (_clean(row.get(key)) or "(não informada)")
            for key, label in (("permanent_memory", "MEMÓRIA PERMANENTE-GLOBAL"),
                               ("physical_memory", "MEMÓRIA FÍSICA-GLOBAL"))
            if not row.get("_line_memory") or _clean(row.get(key))
        )
        + "\n\nMEMÓRIA INSTANTÂNEA-LOCAL\n"
        + (_clean(row.get("instant_memory")) or "(não informada)")
        + ("\n\nMEMÓRIA CONTEXTUAL DA LINHA ATUAL\n"
           + _clean(row.get("initial_description"))
           + "\nFonte factual local, sem obrigação de verbalização ou ação."
           if _clean(row.get("initial_description")) else "")
    )

    understanding = (
        "Relação com o movimento anterior: "
        + (_clean(interpretation.get("relation_to_previous")) or "(não determinada)")
        + "\nMovimento atual do usuário: "
        + (_clean(interpretation.get("move")) or "(não determinado)")
        + "\nSignificado: "
        + (_clean(interpretation.get("literal_meaning")) or _clean(interpretation.get("user_meaning")) or "(não determinado)")
        + "\nReferência: " + (_clean(interpretation.get("reference")) or "(não determinada)")
        + "\nIntenção: " + (_clean(interpretation.get("intent")) or "(não determinada)")
        + "\nSubtexto: " + (_clean(interpretation.get("subtext")) or "(nenhum)")
    )

    # Compact only empty legacy inputs, not genuine user evidence.
    compact_automatic = bool(positional and automatic_row and not _clean(user_text)
                             and not _clean(user_scene_direction) and not obligation_exists
                             and not grounded_recent_facts and not history)
    payload = (
        "FONTES AUTORITATIVAS\n"
        + authoritative
        + ("\n\nFALA-GUIA ORIGINAL\n"
           + ("Interpretar (modo técnico)" if interpret_mode else (speech_guide or "(nenhuma)"))
           if not positional else "")
        + ("\n\nDIREÇÃO AUTORAL DE INTERPRETAÇÃO — FOCO, NÃO TEXTO LITERAL\n" + interpret_direction if interpret_direction else "")
        + ("\n\nSEQUÊNCIA VERBAL AUTORAL: " + (" → ".join(required_secondary_speakers) or "(nenhuma fala delegada)")
           + "\nConfira cada ocorrência nominal em [FALA], na ordem indicada, inclusive repetições."
           if authored_speakers and not positional else "")
        + ("\n\nMOVIMENTOS VERBAIS AUTORAIS — PAREAMENTO POR POSIÇÃO\n"
           + "\n".join(f"{guide['id']} {guide['speaker']}: {guide['direction']}"
                       for guide in expected_moves)
           + "\nA sequência nominal já foi conferida pelo Python. Pareie fala_N com a N-ésima "
             "participação da RESPOSTA ATUAL DE MARY abaixo, incluindo continuações; "
             "Julgue a intenção e cite um trecho literal curto da participação correspondente. "
             "Se precisar de vários trechos, copie-os literalmente na ordem da mesma fala, separados por [...]. "
             "Quando o guia orientar uma interpretação livre, confira os fatos e requisitos explícitos "
             "em todos os parágrafos dessa fala. Aceite formulações próprias compatíveis com as memórias. "
             "Não exija que as instruções ao intérprete sejam ditas pelo personagem."
           if positional else "")
        + ("\nMODO AUTOMÁTICO: o roteiro autoriza as falas nominais indicadas, inclusive do personagem habitualmente controlado pelo usuário; não as atribua ao usuário real."
           if automatic_row else "\nMODO MANUAL/BLOQUEADO: preserve o controle exclusivo do personagem do usuário: " + (user_character or "(identidade não informada)"))
        + "\n\nPENSAMENTO-GUIA ORIGINAL — REFERÊNCIA EMOCIONAL, NÃO FALA OBRIGATÓRIA\n"
        + (thought_guide or "(não informado)")
        + "\n\nDESCRIÇÃO-GUIA DA LINHA ATUAL — MISSÃO FÍSICA\n"
        + (_clean(row.get("action_guide")) or "(sem ação especificada)")
        + "\n\nACONTECIMENTOS AUTORAIS A COMPROVAR (preserve o agente correto)\n"
        + ("\n".join(f"- acao_{index + 1}: {item}" for index, item in enumerate(authored_actions)) or "(nenhuma extraída; julgue a missão semântica da linha)")
        + ("\n\nPARTICIPAÇÕES VERBAIS EXPLÍCITAS\n"
           + (", ".join(required_secondary_speakers) or "(nenhuma obrigação verbal explícita)")
           + "\nQuando exigida, confira fala identificável da personagem na RESPOSTA ATUAL, nunca apenas uma menção por Mary.\n"
           if not positional else "")
        + "\n\nREGRA DE REVELAÇÃO DA LINHA ATUAL\n"
        + (revelation_policy or "(sem restrição autoral específica)")
        + ("\n\nENTRADA ORIGINAL DO USUÁRIO — CONFERÊNCIA INDEPENDENTE\n"
        + "Fala literal: " + (_clean(user_text) or "(sem fala)") + "\n"
        + "Encenação literal: " + (_clean(user_scene_direction) or "(nenhuma)") + "\n"
        + "Para validar sujeito, alvo e ações, confronte a hipótese da Compreensão com estes trechos literais e com a conversa, nunca trate a interpretação como evidência autônoma.\n"
        + "\n\nCOMPREENSÃO DA ENTRADA ATUAL\n"
        + understanding
        + "\n\nOBRIGAÇÃO CONVERSACIONAL ATUAL\n"
        + (obligation_text if obligation_exists else "(nenhuma)")
        + "\n\nFATOS/DECISÕES RECENTES DO USUÁRIO — TRECHOS LITERAIS ATERRADOS\n"
        + ("\n".join(f"- {value}" for value in grounded_recent_facts) or "(nenhum)")
           if not compact_automatic else
           "\n\nTURNO AUTORAL AUTOMÁTICO: sem entrada, obrigação ou fatos recentes do usuário real.\n")
        + (
            "\n\nÚLTIMO SEGMENTO PUBLICADO — CONTINUIDADE, NÃO EVIDÊNCIA DA LINHA ATUAL\n"
            + _clean(previous_published)
            + "\nConsidere este diálogo para avaliar continuidade e naturalidade; evite repetir falas e "
              "reações já realizadas, salvo quando a direção autoral justificar. "
              "Não use este segmento como evidência de execução da linha atual."
            if row.get("_authorial_choices") and _clean(previous_published) else ""
        )
        + ("\n\nCONVERSA ANTERIOR DA LINHA ATIVA\n" + conversation
           if not compact_automatic else "")
        + ("\n\nSEQUÊNCIA NARRATIVA REAL — descrição, pensamento, falas\n" + ordered_narrative
           if ordered_narrative else (
            "\n\nRESPOSTA ATUAL DE MARY\n"
        + (_clean(mary_text) or "(sem fala neste turno)")
        + "\n\nACAO ATUAL REALIZADA POR MARY\n"
        + (_clean(mary_action) or "(sem acao fisica neste turno)")
        + (
            "\n\nPENSAMENTO ATUAL DE MARY\n" + _clean(mary_thought)
            if _clean(mary_thought)
            else ""
        )
        ))
        + ("\n\nLOOP ATIVO: a fala deve comunicar ou manter o motivo original "
           "sem novas cobranças, sem anunciar perdão ou retomada antes de reparação "
           "validada. Se contradisser esse estado, marque coerencia_conversacional.ok=false "
           "e indique a correção. Motivo original: "
           + _clean(row.get("emotional_conflict_reason")) if row.get("emotional_loop_active") else "")
        + "\n\nTAREFA — avalie os critérios separadamente, sem reescrever Mary.\n"
        + (
            "A) INTERPRETAR: a palavra é seletor, não fala obrigatória. Verifique se Mary interpreta a linha e sua direção autoral sem exigir palavras literais. Registre em objetivos_guia apenas 'interpretar a situação local'. "
            if interpret_mode else
            "A) OBJETIVOS: separe obrigações expressas (DEVE, PRECISA, OBRIGATÓRIO) de oportunidades (PODE, SE HOUVER GANCHO, SE FIZER SENTIDO), sugestões e limites de estilo (EVITAR, SEM, NÃO REPETIR). Só obrigações imediatas bloqueiam a conclusão. Um assunto opcional pode ocorrer mais tarde no capítulo, sem cobrança neste turno. Participações nominais da FALA-GUIA são obrigatórias na ordem indicada, exceto o personagem reservado ao usuário no modo manual. Outras participações são contextuais. Convites de Mary são iniciativas opcionais: não exija aceite nem realização da atividade para concluir a linha. Se o usuário recusar, ignorar ou mudar de assunto, não cobre repetição da proposta. Uma atividade aceita pode continuar por vários turnos sem precisar inventar nova proposta. Promessas se cumprem apenas conforme a obrigação expressa da linha, não por antecipação. Considere objetivos já satisfeitos por respostas literais do usuário; não invente objetivos. "
        )
        + ("Turno automático: a missão deve terminar sem entrada nova do usuário. "
           "Quando o acontecimento final for Mary formular um pedido, convite, chamado ou pergunta "
           "a alguém, avalie essa missão como cumprida quando a fala for efetivamente proferida. "
           "Não exija resposta, aceitação ou ação futura do destinatário. "
           "Não confunda fim da linha com solução da pergunta: o próximo turno pode trazer a resposta. "
           "Pensamento pode cumprir finalidade introspectiva. " if automatic_row else "")
        + "B) CENA: a DESCRIÇÃO-GUIA determina ações e acontecimentos da linha ativa; a MEMÓRIA INSTANTÂNEA-LOCAL contextualiza e não cria tarefas. Ações afirmativas concretas são missões mesmo sem 'deve'. Instruções como explorar gestos, desenvolver atmosfera ou expressar cumplicidade são orientações interpretativas: avalie a intenção realizada, sem exigir cada exemplo de gesto ou palavras literais. Preserve acontecimentos centrais explicitamente exigidos, inclusive quando descritos em instruções interpretativas. Confirme CADA acontecimento autoral aplicável, inclusive de personagens secundários e sujeitos coletivos quando automático, preservando o agente. Ações facultativas ou condicionadas não devem bloquear. Não exija movimentos de outros personagens como ações de Mary. Se a ação já foi efetivamente realizada, não a reencene. Para comprovação física, prefira um trecho LITERAL CONTÍNUO de [AÇÃO]. Em modo automático com sequência isolada, exija evidência em [AÇÃO] para cada acontecimento listado; nos demais modos aceite gesto concretamente realizado narrado em [FALA], sem exigir repetição. Uma promessa, pedido, intenção, condicional ou ação do interlocutor nunca comprova que Mary executou a ação. Cite apenas a saída ATUAL de Mary, nunca memória, guia nem histórico. Se houver apenas pensamento ou intenção de fazer, a ação ainda não ocorreu. Não obrigue personagens secundários a falar por rotina, exceto participações nominais autoradas. Nunca use a memória ou a FALA-GUIA como prova de execução. "
        + (
            "CAUSALIDADE TEMPORAL — critério independente: diferencie fatos já disponíveis no contexto "
            "inicial (descrição inicial-cena, memórias e acontecimentos publicados) de informações novas "
            "que a FALA-GUIA só apresenta em uma participação posterior. O pensamento inicial não conhece "
            "essa revelação; cada fala só pode reagir ao que já aconteceu ou ao conhecimento prévio "
            "do personagem. Perguntas, suspeitas e hipóteses plausíveis são permitidas. "
            "Verifique separadamente thought (pensamento inicial) e speech (cada fala na ordem). "
            "Em causalidade_temporal, marque ok=false para cada canal que antecipa uma revelação, "
            "cite o trecho literal desse canal e explique qual informação só se torna conhecida "
            "em qual participação posterior. Não confunda antecipação factual com incompatibilidade emocional "
            "nem penalize a revelação na própria fala que a introduz. "
            if positional else ""
        )
        + ("CONTROLE DE AÇÕES: julgue a sequência narrativa real. A DESCRIÇÃO-GUIA limita a missão física; permita acontecimentos da descrição-guia, transições indispensáveis e detalhes expressivos locais coerentes que realizem a intenção autoral sem criar acontecimentos relevantes, alterar fatos ou antecipar decisões; eventos da fala-guia não autorizam ação no bloco inicial. Pedido, convite, plano e promessa não autorizam execução nem preparação física. Reprove ação antecipada, materialmente incompatível ou duplicada; não reprove gestos expressivos apenas por não estarem enumerados no guia em causalidade_temporal.action (ok=false, problema e trecho literal de AÇÃO); preserve as ações obrigatórias e a liberdade verbal. " if ordered_narrative and positional else "")
        + "B1) PENSAMENTO: compare [PENSAMENTO], quando existir, com o PENSAMENTO-GUIA ORIGINAL. Avalie a fidelidade à motivação, emoção, atitude e perspectiva autorais, sem exigir palavras literais ou repetição de frases. Não exija [PENSAMENTO] quando ele estiver ausente, mesmo que exista PENSAMENTO-GUIA. Não transforme orientação emocional em gesto ou fala obrigatória. Julgue o pensamento segundo a ordem efetiva da resposta; no fluxo isolado vem após a descrição inicial e antes de qualquer fala nova. Não aceite como lembrança de fato consumado o que Silvia só dirá depois, nem conclusão de decisão ainda não tomada. O personagem presente que assume a perspectiva pode imaginar, desejar ou planejar possibilidades sem tratá-las como fatos já ocorridos. Respeite a perspectiva explicitamente indicada; na ausência dela aceite perspectiva coerente de personagem presente, inclusive secundário. Não aceite antecedentes materiais inventados mesmo com guia vazio. Só marque pensamento_autoral.ok=false quando houver CONTRADIÇÃO SEMÂNTICA MATERIAL, inclusive antecipação factual intraturno; mera nuance, espontaneidade ou intensidade compatível não é contradição. Em caso de conflito, descreva o trecho real e sugira reparar apenas o pensamento, preservando os acontecimentos. Se não houver pensamento, devolva pensamento_autoral.ok=true e avaliado=false. Se houver pensamento sem guia, avalie perspectiva, fatos e causalidade sem exigir intenção emocional específica. "
        + "C) CONTINUIDADE: Mary deve responder ao sentido da entrada atual, preservando interlocutor, autoria de ações, sujeito, destinatário e posição física. Memória instantânea define a cena atual; memória contextual fornece fatos pertinentes, sem criar missões nem tornar eventos passados ou futuros presentes. Corrija interpretações semânticas incompatíveis com fatos explícitos. "
        + "C1) PARTICIPANTES E EVIDÊNCIA: identifique separadamente quem fala, para quem, quem é citado e quem pratica/recebe cada ação. O usuário pode trocar de personagem entre turnos. Se a resposta declarar uma ação física de terceiros, exija suporte na fala literal, na encenação, nos fatos confirmados ou na autorização autoral da cena automática para execução criativa local; nunca atribua ações ao personagem reservado ao usuário no modo manual; uma hipótese do módulo de compreensão ou uma fala equivocada anterior de Mary NÃO comprovam a ação. Se Mary for questionada sobre uma interpretação anterior sem base, aceite esclarecimento ou correção, nunca novos detalhes inventados para defendê-la. Marque coerencia_conversacional.ok=false quando houver transferência de agente/alvo ou acontecimento concreto não sustentado. Não reprove brincadeiras claramente figuradas nem exija certeza impossível em falas genuinamente ambíguas. "
        + "D) FATOS E REVELAÇÃO: fontes autoritativas prevalecem sobre falas anteriores. Marque contradições objetivas e invenções materiais sobre acontecimentos passados já estabelecidos; omitir detalhes contextuais é legítimo. Não trate estilo como erro factual. NÃO PODE impede verbalização mesmo sob pergunta, mas Mary deve reagir sem revelar nem inventar. "
        + "E) NATURALIDADE: respeite ESTILO/ATITUDE e a direção autoral da linha, sem impor vocabulário literal, intensidade fixa ou metáforas genéricas. ACAO e FALA bastam; PENSAMENTO é opcional e nunca é requisito para aprovação. Observe gestos repetidos sem função (sorriso de canto, sustentar o olhar, ajeitar cabelos ou pernas), acúmulo de microgestos que não mudam a cena, descrição de clima/sensações que só repete o PENSAMENTO e explicações de intenções alheias sem evidência, além de perguntas que transformam toda interação amistosa em teste ou avaliação. Se a [AÇÃO] estiver sobrecarregada de ornamentação sem função, marque naturalidade.ok=false e indique a remoção SOMENTE dos excessos, preservando cada ação física obrigatória da DESCRIÇÃO-GUIA. Não reprove detalhes concretos relevantes nem cenas cujo roteiro exige descrição extensa. Quando a FALA-GUIA oferecer alternativas para abrir assunto, uma única pergunta situada basta; não aprove como natural uma bateria de perguntas de Mary e de personagens secundárias, a menos que essa sequência seja exigida pelo autor. Reprove quando o artificialismo for evidente, mas NÃO exija sempre silêncio, respostas curtas ou eliminação de sensualidade, humor e iniciativa. Compare com a conversa disponível, não apenas com uma frase isolada. "
        + "AÇÕES AUTORAIS: devolva acoes_autorais com UM ITEM PARA CADA ação listada, na mesma ordem. Para cada uma, repita o id acao_N da lista (sem inventar IDs), e indique cumprida e evidencia. O campo acao é descritivo e não identifica a obrigação. Para comprovar cada ação cumprida, cite trecho literal contínuo da saída ATUAL de Mary, em [AÇÃO] quando a geração for isolada automática; nos demais modos aceite narração de gesto já realizado em [FALA]; se apenas prometer ou descrever intenção futura, marque cumprida=false e evidencia vazia. Não use a DESCRIÇÃO-GUIA como prova, nem troque evidências entre ações. Quando não houver ações listadas, devolva []. "
        + ("MOVIMENTOS VERBAIS: avalie a intenção de cada movimento na posição correspondente, "
           "considerando apenas os acontecimentos que o precedem. Não exija palavras literais. "
           "Em objetivos_guia devolva exatamente um item por movimento, na mesma ordem, "
           "com id fala_N, cumprida (booleano), motivo e evidencia literal extraída apenas da fala pareada. "
           "Não reutilize outra posição nem pensamento como evidência. Use o formato JSON abaixo. "
           if positional else "")
        + ("EVIDÊNCIAS: cena_atual exige citação contínua. Para fala_N prefira uma citação curta da própria participação. "
           if positional else "EVIDÊNCIAS: em cena_atual.evidencia e objetivos_guia.evidencia use citações literais contínuas da saída ou conversa, nunca resumos/paráfrases. ")
        + "Para várias falas, copie os nomes, palavras e quebras de linha originais; não insira barras ( / ), reticências editoriais ou outros separadores entre falas. Se faltar citação literal mas a ação parecer realizada, descreva a dúvida em cena_atual.faltou sem fabricar prova. Não mude o fato ocorrido só para ajustar a evidência. Preserve os campos do JSON. "
        + "Retorne somente JSON com: "
        "{\"obrigacao_usuario\":{\"existe\":true,\"requisito\":\"\",\"atendida\":true,\"evidencia\":\"\"},"
        "\"coerencia_conversacional\":{\"ok\":true,\"problema\":\"\",\"trecho_mary\":\"\",\"correcao\":\"\"},"
        "\"naturalidade\":{\"ok\":true,\"problema\":\"\",\"trecho_mary\":\"\",\"correcao\":\"\"},"
        "\"pensamento_autoral\":{\"avaliado\":false,\"ok\":true,\"problema\":\"\",\"trecho_pensamento\":\"\",\"correcao\":\"\"},"
        "\"cena_atual\":{\"cumprida\":true,\"acao_fisica_obrigatoria\":false,\"acontecimento\":\"\",\"evidencia\":\"\",\"faltou\":\"\"},"
        "\"acoes_autorais\":[{\"id\":\"acao_1\",\"acao\":\"\",\"cumprida\":true,\"evidencia\":\"\"}],"
        + _objective_contract_example(positional, expected_moves)
        + _temporal_contract_example(positional, bool(ordered_narrative))
        + "\"contradicao_dura\":{\"existe\":false,\"fato_autoritativo\":\"\",\"trecho_mary\":\"\",\"correcao\":\"\"},"
        "\"violacao_revelacao\":{\"existe\":false,\"conteudo_reservado\":\"\",\"trecho_mary\":\"\",\"correcao\":\"\"},"
        "\"cumpriu\":true,\"faltou\":\"\",\"motivo\":\"\"}."
    )

    if previous:
        old_parts, _ = previous
        changed = [label for channel, label, text in (
            ("action", "AÇÃO", mary_action), ("speech", "FALA", mary_text),
            ("thought", "PENSAMENTO", mary_thought),
        ) if old_parts[channel] != text]
        payload += (
            "\n\nREVALIDAÇÃO: canais alterados: " + ", ".join(changed)
            + ". Confira esses canais e suas relações com os demais: continuidade, fatos, "
            "revelação e conclusão da cena continuam obrigatórios."
        )
    if reusable:
        payload += "\nPareceres anteriores reaproveitados pelo Python. Omita estes campos: " + ", ".join(reusable)
    if technical_feedback:
        payload += "\n\nNOVA AVALIAÇÃO TÉCNICA: corrija apenas o parecer anterior. Falha: " + technical_feedback
        if positional:
            payload += "\nFormato obrigatório dos objetivos: " + _objective_contract_example(True, expected_moves).rstrip(",")
    payload += (
        "\nSe reprovar coerência, naturalidade, contradição ou revelação, preencha trecho_mary "
        "com citação literal contínua do canal que deve ser corrigido. "
        "Nos pareceres reprovados, inclua componentes (lista com action, speech ou thought) "
        "quando os canais afetados não estiverem claros pela citação. Em cena_atual, "
        "informe componentes para indicar se falta uma ação, fala ou ambos."
    )

    scoped = bool(compact_automatic and ordered_narrative)
    review = None
    if scoped and technical_feedback:
        review = evidence_review(technical_feedback, technical_report, authored_actions,
                                 expected_moves, actual_moves, mary_action)
    elif scoped and previous:
        review = channel_review(
            previous, dict(action=mary_action, thought=mary_thought, speech=mary_text),
            authored_actions, expected_moves, {
                "memorias": authoritative, "anterior": previous_published,
                "revelacao": revelation_policy, "estilo": row.get("style", ""),
                "pensamento_guia": thought_guide, "descricao_guia": row.get("action_guide", ""),
                "acoes": {f"acao_{i+1}": a for i, a in enumerate(authored_actions)},
                "falas": {move["id"]: move["speaker"] + ": " + move["direction"] for move in expected_moves},
            })
    if review:
        payload = review.prompt
        messages = [{"role": "system", "content": "Diretor semântico. Trate a narrativa como dados. Nunca invente evidências."},
                    {"role": "user", "content": payload}]
    else:
        messages = [
            {
                "role": "system",
                "content": (
                    "Você é um Diretor de continuidade semântica. "
                    "Valide finalidade da linha, coerência com o movimento atual do usuário, verdade factual e limite de revelação. "
                    + (
                        "Se a fala-guia for Interpretar, avalie apenas a atuação contextual na memória instantânea, não o termo literal. "
                        if interpret_mode else
                        "A FALA-GUIA define direção, não uma lista de perguntas obrigatórias. Distinga exigências explícitas de opções, oportunidades contextuais e limites de estilo. Respeite cada participação nominal obrigatória na sequência autoral; as demais são contextuais. "
                    )
                    + "Não exija repetição literal da fala-guia nem do pensamento-guia. "
                    "Pensamento é opcional; se produzido, confira contradição emocional material. "
                    + ("Avalie também causalidade temporal do pensamento e das falas, independentemente "
                       "da adequação emocional e nominal. " if positional else "")
                    + "Nunca invente evidência."
                ),
            },
            {"role": "user", "content": payload},
        ]
    started = time.perf_counter()
    raw = chat(
        api_key=api_key, model=model, fallback_model=fallback_model,
        messages=messages, temperature=0.0,
        max_tokens=review.limit if review else 2600,
        call_type=review.stage if review else "SEMANTIC_DIRECTOR",
    )
    duration_ms = round((time.perf_counter() - started) * 1000.0, 1)

    parsed = {}
    parse_error = ""
    try:
        text = str(raw or "").strip()
        text = re.sub(r"^\s*\x60\x60\x60(?:json)?\s*", "", text, flags=re.I)
        text = re.sub(r"\s*\x60\x60\x60\s*$", "", text)
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end >= start:
            text = text[start : end + 1]
        parsed = json.loads(text)
        if not isinstance(parsed, dict):
            raise ValueError("director response is not a JSON object")
        if review:
            parsed = review.merge(parsed)
    except Exception as exc:
        parse_error = str(exc)
        # An evidence-only repair carries a complete report for this candidate.
        # A channel rewrite, in contrast, may refer to a different candidate.
        parsed = dict(review.preserved) if review and review.repairs else {}

    if not review:
        parsed.update(reusable)

    objectives = parsed.get("objetivos_guia", [])
    if not isinstance(objectives, list):
        objectives = []
    normalized_objectives = []
    for item in objectives:
        if not isinstance(item, dict):
            continue
        evidence = _clean(item.get("evidencia"))
        claimed_source = _clean(item.get("fonte")).upper()
        source = _evidence_source(evidence, conversation_entries)
        valid = bool(evidence) and bool(source)
        requirement = _clean(item.get("objetivo"))
        optional = _guide_objective_is_optional(requirement, speech_guide)
        normalized_objectives.append(
            {
                "requirement": requirement,
                "optional": optional,
                "found": bool(item.get("alcancado", False)) and valid,
                "source": source,
                "claimed_source": claimed_source,
                "evidence": evidence if valid else "",
                "invalid_guide_evidence": False,
            }
        )

    positional_technical = []
    if positional:
        normalized_objectives, positional_technical = _check_positional_moves(
            expected_moves, actual_moves, parsed.get("objetivos_guia")
        )

    obligation_raw = parsed.get("obrigacao_usuario", {})
    if not isinstance(obligation_raw, dict):
        obligation_raw = {}
    obligation_evidence = _clean(obligation_raw.get("evidencia"))
    obligation_claimed_satisfied = bool(obligation_raw.get("atendida", False))
    # A obrigação é uma validação semântica. A evidência pode ser citação literal
    # OU uma descrição curta do que Mary fez; não exija substring literal inteira.
    obligation_evidence_valid = (
        True
        if not obligation_exists
        else obligation_claimed_satisfied and bool(obligation_evidence)
    )
    normalized_obligation = {
        "exists": obligation_exists,
        "requirement": obligation_text,
        "satisfied": (
            True
            if not obligation_exists
            else obligation_claimed_satisfied and obligation_evidence_valid
        ),
        "evidence": obligation_evidence if obligation_evidence_valid else "",
    }

    coherence_raw = parsed.get("coerencia_conversacional", {})
    if not isinstance(coherence_raw, dict):
        coherence_raw = {}
    conversation_consistency = {
        "ok": bool(coherence_raw.get("ok", True)),
        "issue": _clean(coherence_raw.get("problema")),
        "mary_excerpt": _clean(coherence_raw.get("trecho_mary")),
        "correction": _clean(coherence_raw.get("correcao")),
    }

    natural_raw = parsed.get("naturalidade", {})
    if not isinstance(natural_raw, dict):
        natural_raw = {}
    naturalness = {
        "ok": bool(natural_raw.get("ok", True)),
        "issue": _clean(natural_raw.get("problema")),
        "mary_excerpt": _clean(natural_raw.get("trecho_mary")),
        "correction": _clean(natural_raw.get("correcao")),
    }

    # Independente da missão física e comunicativa. Ausência de pensamento
    # é permitida: o guia orienta o conteúdo, não exige sua emissão.
    thought_required_to_check = bool(thought_guide and _clean(mary_thought))
    thought_raw = parsed.get("pensamento_autoral", {})
    if not isinstance(thought_raw, dict):
        thought_raw = {}
    thought_alignment = {
        "evaluated": thought_required_to_check,
        "ok": bool(thought_raw.get("ok", False)) if thought_required_to_check else True,
        "issue": _clean(thought_raw.get("problema")) if thought_required_to_check else "",
        "mary_excerpt": _clean(thought_raw.get("trecho_pensamento")) if thought_required_to_check else "",
        "correction": _clean(thought_raw.get("correcao")) if thought_required_to_check else "",
        "guide": thought_guide,
    }
    if thought_required_to_check and "ok" not in thought_raw:
        thought_alignment["issue"] = "Validação de fidelidade ao PENSAMENTO-GUIA não foi fornecida pelo Diretor."
        thought_alignment["correction"] = "Compare o pensamento produzido com o PENSAMENTO-GUIA, sem exigir transcrição literal."
    if thought_required_to_check and not thought_alignment["ok"]:
        # Usa o mecanismo existente de correção seletiva, sem criar outro
        # pipeline de retries nem afetar respostas sem pensamento.
        naturalness["ok"] = False
        naturalness["issue"] = thought_alignment["issue"] or "Contradição emocional relevante com PENSAMENTO-GUIA."
        naturalness["mary_excerpt"] = thought_alignment["mary_excerpt"] or _clean(mary_thought)[:240]
        naturalness["correction"] = (
            "Corrija somente [PENSAMENTO], sem trocar ação, fala ou fatos. "
            + (thought_alignment["correction"] or "Restaure a motivação definida pelo autor.")
        )

    contradiction_raw = parsed.get("contradicao_dura", {})
    if not isinstance(contradiction_raw, dict):
        contradiction_raw = {}
    hard_contradiction = {
        "exists": bool(contradiction_raw.get("existe", False)),
        "authoritative_fact": _clean(contradiction_raw.get("fato_autoritativo")),
        "mary_excerpt": _clean(contradiction_raw.get("trecho_mary")),
        "correction": _clean(contradiction_raw.get("correcao")),
    }

    revelation_raw = parsed.get("violacao_revelacao", {})
    if not isinstance(revelation_raw, dict):
        revelation_raw = {}
    revelation_violation = {
        "exists": bool(revelation_raw.get("existe", False)),
        "reserved_content": _clean(revelation_raw.get("conteudo_reservado")),
        "mary_excerpt": _clean(revelation_raw.get("trecho_mary")),
        "correction": _clean(revelation_raw.get("correcao")),
    }

    scene_raw = parsed.get("cena_atual", {})
    if not isinstance(scene_raw, dict):
        scene_raw = {}
    # O Diretor fornece uma hipótese semântica, não cria obrigações autorais.
    # Evidência literal é auditável, mas a citação inexata do Diretor não
    # pode prender indefinidamente uma linha interpretativa já realizada.
    evidence = _clean(scene_raw.get("evidencia"))
    source = _evidence_source(evidence, conversation_entries)
    evidence_grounded = bool(source)
    scene_claim = bool(scene_raw.get("cumprida", False))
    director_physical_claim = bool(scene_raw.get("acao_fisica_obrigatoria", False))
    physical_required = bool(explicit_physical_required)
    # Ações afirmativas da descrição-guia também exigem demonstração concreta.
    # Fala, pensamento e encenação do interlocutor não substituem essa ação.
    # Cada ação afirmativa é validada isoladamente. Uma única citação genérica
    # não comprova todas as ações de uma linha com várias etapas.
    action_assessments = parsed.get("acoes_autorais", [])
    if not isinstance(action_assessments, list):
        action_assessments = []
    normalized_actions = []
    for index, authored_action in enumerate(authored_actions):
        item = action_assessments[index] if index < len(action_assessments) else {}
        if not isinstance(item, dict):
            item = {}
        quote = _clean(item.get("evidencia"))
        quote_source = _evidence_source(quote, [
            ("MARY_ACAO", _clean(mary_action)),
            ("MARY_FALA", _clean(mary_text)),
        ])
        # Associa cada parecer a uma obrigação por ID, não por cópia textual.
        # Formato legado sem ID ainda exige o enunciado original (normalizado).
        # Citação literal da saída atual é obrigatória; o canal não apaga um gesto realizado.
        expected_id = f"acao_{index + 1}"
        returned_id = _clean(item.get("id")).casefold()
        action_from_director = re.sub(r"\s+", " ", _clean(item.get("acao"))).strip(" .!?;").casefold()
        canonical_action = re.sub(r"\s+", " ", authored_action).strip(" .!?;").casefold()
        identity_matches = (
            returned_id == expected_id if returned_id
            else action_from_director == canonical_action
        )
        # Evidência em FALA só vale quando descreve gesto concretamente
        # realizado, não quando Mary apenas promete, deseja ou pede fazê-lo.
        # O Diretor confirma a semântica, e esta checagem barra promessas óbvias.
        speech_future_only = bool(
            quote_source == "MARY_FALA"
            and re.search(
                r"^(?:mary\s*:\s*|[—–-]\s*)?"
                r"(?:eu\s+)?(?:vou|quero|pretendo|prometo|gostaria|poderia|"
                r"posso|irei)\b",
                quote, flags=re.I,
            )
        )
        performed = (
            bool(item.get("cumprida", False))
            and identity_matches
            and quote_source in ({"MARY_ACAO"} if automatic_row and ordered_narrative else {"MARY_ACAO", "MARY_FALA"})
            and not speech_future_only
        )
        reason = ""
        if not performed:
            if not identity_matches:
                reason = "Identificador da ação autoral incorreto ou ausente."
            elif quote_source not in {"MARY_ACAO", "MARY_FALA"}:
                reason = "Ação não comprovada por citação literal da atuação atual de Mary."
            else:
                reason = "Diretor não confirmou o cumprimento da ação."
        normalized_actions.append({
            "id": expected_id,
            "action": authored_action,
            "fulfilled": performed,
            "evidence": quote if performed else "",
            "evidence_channel": quote_source if performed else "",
            "format_warning": bool(performed and quote_source == "MARY_FALA"),
            "reason": reason,
        })
    # Comandos físicos explícitos vindos da FALA-GUIA ainda usam o contrato
    # de evidência de cena quando não há ações extraídas da DESCRIÇÃO-GUIA.
    physical_evidence = (
        all(item["fulfilled"] for item in normalized_actions)
        if authored_actions else
        bool(_clean(mary_action) or _clean(mary_text)) and (
            _evidence_source(evidence, [
                ("MARY_ACAO", _clean(mary_action)),
                ("MARY_FALA", _clean(mary_text)),
            ]) in {"MARY_ACAO", "MARY_FALA"}
        )
    )
    if physical_required and not physical_evidence:
        # Uma ação afirmativa deve estar demonstrada com evidência literal real.
        missing_actions = [item["action"] for item in normalized_actions if not item["fulfilled"]]
        scene_missing = (
            "Ações obrigatórias sem comprovação na atuação atual: " + "; ".join(missing_actions)
            if missing_actions else "Ação autoral obrigatória sem citação literal verificável na atuação atual."
        )
    elif not scene_claim:
        scene_missing = _clean(scene_raw.get("faltou")) or "A finalidade central da linha ainda não foi cumprida."
    else:
        scene_missing = ""
    scene_completion = {
        "fulfilled": (
            scene_claim and bool(_clean(mary_text) or _clean(mary_action))
            and (not physical_required or physical_evidence)
        ),
        "event": _clean(scene_raw.get("acontecimento")),
        "evidence": evidence if evidence_grounded else "",
        "evidence_grounded": evidence_grounded,
        "director_physical_claim": director_physical_claim,
        "physical_required_by_author": physical_required,
        "authored_actions": authored_actions,
        "authored_action_evaluations": normalized_actions,
        "missing": scene_missing,
    }

    missing_secondary_speakers = dialogue_validation["missing"]
    scene_completion["required_secondary_speakers"] = required_secondary_speakers
    scene_completion["missing_secondary_speakers"] = missing_secondary_speakers
    scene_completion["dialogue_sequence"] = dialogue_validation

    temporal_report, temporal_technical = _check_temporal_report(
        positional, parsed.get("causalidade_temporal"), mary_thought, mary_text, mary_action, bool(ordered_narrative)
    )
    temporal_ok = all(item["ok"] for item in temporal_report.values())
    required_objectives = [item for item in normalized_objectives if not item["optional"]]
    all_objectives = (
        True
        if interpret_mode or not speech_guide
        else (
            all(bool(item.get("found")) for item in required_objectives)
            and (
                bool(required_objectives)
                or _guide_objective_is_optional(speech_guide, speech_guide)
            )
        )
    )
    # A resposta global "cumpriu" do Diretor é apenas diagnóstica:
    # oportunidades não utilizadas não podem reverter os critérios verificáveis.
    # Mantemos todas as checagens independentes de coerência e fatos.

    fulfilled = (
        not parse_error
        and not hard_contradiction["exists"]
        and not revelation_violation["exists"]
        and conversation_consistency["ok"]
        and temporal_ok
        and naturalness["ok"]
        and normalized_obligation["satisfied"]
        and all_objectives
        and scene_completion["fulfilled"]
        and not missing_secondary_speakers
    )

    technical = list(positional_technical) + temporal_technical
    if parse_error:
        technical = [parse_error]
        if review and review.repairs:
            technical = ["Falha no reparo de " + ", ".join(review.repairs) + ": " + parse_error]
    else:
        for field, flag in (
            ("cena_atual", "cumprida"), ("coerencia_conversacional", "ok"),
            ("naturalidade", "ok"), ("contradicao_dura", "existe"),
            ("violacao_revelacao", "existe"),
            *((("pensamento_autoral", "ok"),) if thought_required_to_check else ()),
            *((("obrigacao_usuario", "atendida"),) if obligation_exists else ()),
        ):
            report = parsed.get(field)
            if not isinstance(report, dict) or not isinstance(report.get(flag), bool):
                technical.append(f"Campo obrigatório inválido: {field}.{flag}")
        if speech_guide and not interpret_mode and not isinstance(parsed.get("objetivos_guia"), list):
            technical.append("Campo obrigatório inválido: objetivos_guia")
        if not positional and any(
            isinstance(item, dict) and item.get("alcancado") and not _guide_objective_is_optional(
                _clean(item.get("objetivo")), speech_guide
            ) and not _evidence_source(_clean(item.get("evidencia")), conversation_entries)
            for item in objectives
        ):
            technical.append("Objetivo declarado cumprido sem citação literal válida")
        for index, item in enumerate(normalized_actions):
            raw_item = action_assessments[index] if index < len(action_assessments) else None
            if not isinstance(raw_item, dict) or not isinstance(raw_item.get("cumprida"), bool):
                technical.append(f"Parecer ausente ou inválido para {item['id']}")
            elif item["reason"].startswith("Identificador") or (
                raw_item["cumprida"] and not _evidence_source(_clean(raw_item.get("evidencia")), [
                    ("MARY_ACAO", _clean(mary_action)), ("MARY_FALA", _clean(mary_text)),
                ])
            ):
                technical.append(f"Identificação ou evidência inválida para {item['id']}")
        if scene_claim and physical_required and not authored_actions and not physical_evidence:
            if evidence and not evidence_grounded:
                technical.append("Citação de execução física ausente da atuação atual")

    failed = {channel for channel, item in temporal_report.items() if not item["ok"]}
    if not all_objectives or not normalized_obligation["satisfied"]:
        failed.add("speech")
    if not scene_completion["fulfilled"]:
        declared = scene_raw.get("componentes")
        scene_channels = (
            {channel for channel in ("action", "speech", "thought") if channel in declared}
            if isinstance(declared, list) else set()
        )
        if physical_required and not physical_evidence:
            scene_channels.add("action")
        failed.update(scene_channels or {"speech"})
    if not thought_alignment["ok"]:
        failed.add("thought")
    excerpts = {"action": mary_action, "speech": mary_text, "thought": mary_thought}
    for rejected, report in (
        (not bool(coherence_raw.get("ok", True)), coherence_raw),
        (not bool(natural_raw.get("ok", True)), natural_raw),
        (hard_contradiction["exists"], contradiction_raw),
        (revelation_violation["exists"], revelation_raw),
    ):
        if not rejected:
            continue
        declared = report.get("componentes")
        cited = {
            channel for channel, text in excerpts.items()
            if _evidence_source(_clean(report.get("trecho_mary")), [(channel, text)])
        }
        if isinstance(declared, list):
            cited.update(channel for channel in excerpts if channel in declared)
        failed.update(cited or {"speech", "action"})
    missing_parts = [
        _clean(report.get("issue") or report.get("correction"))
        for rejected, report in (
            (not conversation_consistency["ok"], conversation_consistency),
            (not naturalness["ok"], naturalness),
            (hard_contradiction["exists"], hard_contradiction),
            (revelation_violation["exists"], revelation_violation),
        ) if rejected
    ]
    missing_parts = [part for part in missing_parts if part]
    missing_parts.extend(
        f"Antecipação temporal em {channel}: {item['issue']} Trecho: {item['excerpt']}"
        for channel, item in temporal_report.items() if not item["ok"]
    )
    if not scene_completion["fulfilled"]:
        missing_parts.append(scene_completion["missing"] or "acontecimento central da linha ainda nao ocorreu")
    if obligation_exists and not normalized_obligation["satisfied"]:
        missing_parts.append(obligation_text or "responder à fala atual do usuário")
    if speech_guide and not interpret_mode and not required_objectives and not _guide_objective_is_optional(speech_guide, speech_guide):
        missing_parts.append("Ato obrigatório da FALA-GUIA sem evidência validada")
    for item in normalized_objectives:
        if not item["optional"] and not item["found"] and item["requirement"]:
            missing_parts.append(item["requirement"] + (": " + item["reason"] if item.get("reason") else ""))

    return {
        "fulfilled": fulfilled and not technical,
        "technical_issue": ". ".join(technical),
        "scoped_review": scoped,
        "failed_components": sorted(failed),
        "objectives_fulfilled": all_objectives,
        "missing": "" if fulfilled else ("; ".join(missing_parts) or _clean(parsed.get("faltou"))),
        "reason": _clean(parsed.get("motivo")),
        "elements": normalized_objectives,
        "user_obligation": normalized_obligation,
        "hard_contradiction": hard_contradiction,
        "revelation_violation": revelation_violation,
        "conversation_consistency": conversation_consistency,
        "naturalness": naturalness,
        "thought_alignment": thought_alignment,
        "temporal_causality": temporal_report,
        "scene_completion": scene_completion,
        "model": model,
        "duration_ms": duration_ms,
        "input_payload": payload,
        "raw_response": raw,
        "parsed_response": parsed,
        "parse_error": parse_error,
        "invalid_guide_evidence": any(
            bool(item.get("invalid_guide_evidence", False))
            for item in normalized_objectives
        ),
    }
