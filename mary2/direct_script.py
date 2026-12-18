from __future__ import annotations

import json
import re
import time
from copy import deepcopy
from typing import Any

from persistence import read_authorial_values

from openrouter_client import chat


def normalize_dialogue_name(name: str) -> str:
    """Chave de comparação nominal, independente de caixa e espaços."""
    return " ".join(str(name or "").split()).casefold()


def authored_dialogue_moves(speech_guide: str) -> list[dict]:
    """Uma chamada autoral corresponde a um movimento verbal independente."""
    guide = re.sub(r"<br\s*/?>", "\n", str(speech_guide or ""), flags=re.I)
    word = r"[^\W\d_]+(?:[-’'][^\W\d_]+)*"
    pattern = rf"^[ \t]*Interpretar[ \t]+({word}(?:[ \t]+{word})*)[ \t]*:"
    matches = list(re.finditer(pattern, guide, flags=re.I | re.M))
    return [
        {"id": f"fala_{i + 1}", "speaker": " ".join(match.group(1).split()),
         "direction": guide[match.end():matches[i + 1].start() if i + 1 < len(matches) else len(guide)].strip()}
        for i, match in enumerate(matches)
    ]


def authored_dialogue_speakers(speech_guide: str) -> list[str]:
    return [move["speaker"] for move in authored_dialogue_moves(speech_guide)]


def required_dialogue_speakers(speech_guide: str, *, automatic: bool,
                               user_character: str = "") -> list[str]:
    """Em modo manual, a participação do personagem do usuário não é do Redator."""
    speakers = authored_dialogue_speakers(speech_guide)
    if automatic:
        return speakers
    user_key = normalize_dialogue_name(user_character)
    return [name for name in speakers if normalize_dialogue_name(name) != user_key]


def authored_dialogue_opener(speech_guide: str) -> str:
    """Primeira participação nominal autorada, quando houver."""
    speakers = authored_dialogue_speakers(speech_guide)
    return speakers[0] if speakers else ""


DIRECT_HEADERS = {
    "ordem": "order",
    "roteiro": "script_name",
    "tipo": "type",
    "fala-guia": "speech_guide",
    "descrição-guia": "action_guide",
    "descricao-guia": "action_guide",
    "pensamento-guia": "thought_guide",
    "fala gravada": "recorded_speech",
    "modo": "interaction_mode",
    "modo de interação": "interaction_mode",
    "modo de interacao": "interaction_mode",
    "interação": "interaction_mode",
    "interacao": "interaction_mode",
    "prosseguir": "interaction_mode",
    "conflito": "conflict_choice",
    "revelacao": "revelation_policy",
    "revelação": "revelation_policy",
    "estilo / atitude": "style",
    "orgulho ferido": "hurt_style",
    "prompt negativo": "negative_prompt",
    "telegram": "telegram_script",
    "sugestao": "user_suggestion",
    "sugestão": "user_suggestion",
    "direção dos interlocutores": "interlocutor_direction",
    "direcao dos interlocutores": "interlocutor_direction",
    "pré-condição": "precondition",
    "pre-condição": "precondition",
    "vestimenta atual": "wardrobe",
    "ação física / encenação": "physical_action",
    "acao fisica / encenacao": "physical_action",
    "tipo de conclusão": "completion_type",
    "tipo de conclusao": "completion_type",
    "memória recente para roteiro": "recent_memory",
    "memoria recente para roteiro": "recent_memory",
    "memória instantânea": "instant_memory",
    "memoria instantanea": "instant_memory",
    "memória instantânea-local": "instant_memory",
    "fatos_relevantes": "relevant_facts",
    "fatos relevantes": "relevant_facts",
    "memoria instantanea-local": "instant_memory",
    "memória permanente": "permanent_memory",
    "memoria permanente": "permanent_memory",
    "memória permanente-global": "permanent_memory",
    "memoria permanente-global": "permanent_memory",
    "memória física": "physical_memory",
    "memoria fisica": "physical_memory",
    "memória física-global": "physical_memory",
    "memoria fisica-global": "physical_memory",
    "descrição inicial": "initial_description",
    "descricao inicial": "initial_description",
    "descrição inicial-cena": "initial_description",
    "descricao inicial-cena": "initial_description",
}


def _clean(value: Any) -> str:
    return str(value or "").strip()


def conflict_button_labels(row: dict | None) -> tuple[str, str] | None:
    """One sheet cell: conflito[: positive | negative]. No model call."""
    value = _clean((row or {}).get("conflict_choice"))
    if not value:
        return None
    if value.casefold() == "conflito":
        return ("Aceitar", "Recusar")
    match = re.fullmatch(r"conflito\s*:\s*([^|]+)\|\s*([^|]+)", value, flags=re.I)
    if not match or not all(part.strip() for part in match.groups()):
        raise ValueError("CONFLITO inválido: use conflito: opção positiva | opção negativa.")
    return tuple(part.strip() for part in match.groups())


def is_conflict_row(row: dict | None) -> bool:
    return bool((row or {}).get("_conflict_row"))


def hurt_loop_max_interactions(loop_row: dict | None) -> int:
    """Lê o limite autoral da linha LOOP; três é fallback legado.

    Aceita LIMITE_INTERACOES=4 ou descrições como 'após três tentativas'.
    O número limita turnos sem reconciliação, não exige pedido de desculpas.
    """
    text = _clean((loop_row or {}).get("speech_guide"))
    explicit = re.search(r"\bLIMITE[_ ]INTERACOES\s*[:=]\s*(\d+)\b", text, flags=re.I)
    if explicit:
        return max(1, min(20, int(explicit.group(1))))
    natural = re.search(
        r"\b(?:ap[oó]s|depois\s+de|at[eé])\s+"
        r"(um|uma|dois|duas|tr[eê]s|quatro|cinco|seis|sete|oito|nove|dez|\d+)\s+"
        r"(?:intera[çc][õo]es|tentativas|turnos)\b",
        text, flags=re.I,
    )
    if natural:
        names = {"um": 1, "uma": 1, "dois": 2, "duas": 2, "três": 3,
                 "tres": 3, "quatro": 4, "cinco": 5, "seis": 6, "sete": 7,
                 "oito": 8, "nove": 9, "dez": 10}
        word = natural.group(1).casefold()
        return max(1, min(20, names.get(word, int(word) if word.isdigit() else 3)))
    return 3


def resolve_hurt_loop_row(
    guide: dict, origin: dict, attempts: int, max_attempts: int,
    *, repaired: bool = False,
) -> dict:
    """Entrega uma única etapa emocional aos dois canais, sem mover o cursor."""
    resolved = dict(guide)
    resolved["order"] = 0
    resolved["line_id"] = "loop_orgulho_ferido"
    for key in ("instant_memory", "initial_description", "revelation_policy",
                "permanent_memory", "physical_memory"):
        resolved[key] = _clean(origin.get(key))
    for key in ("negative_prompt", "hurt_style"):
        resolved[key] = _clean(origin.get(key)) or _clean(guide.get(key))
    resolved["style"] = " | ".join(filter(None, (
        _clean(guide.get("style")), _clean(resolved.get("hurt_style")),
    )))
    resolved["interaction_mode"] = ""
    if repaired:
        resolved["speech_guide"] = (
            "Interpretar: Mary reconhece a reparação e encerra o conflito "
            "com naturalidade, sem antecipar a próxima linha."
        )
        resolved["style"] = "Alívio e disposição para retomar a conversa."
        resolved["hurt_style"] = ""
        resolved["negative_prompt"] = ""
        return resolved
    if attempts <= 0:
        stage = "Interpretar: Mary manifesta a contrariedade conforme o motivo da linha de origem, sem encerrar a interação."
    else:
        terminal = attempts >= max_attempts
        step = 3 if terminal else (1 if attempts == 1 else 2)
        markers = {
            1: r"\b(?:primeir[ao]|1[ªº])\b",
            2: r"\b(?:segund[ao]|2[ªº])\b",
            3: r"\b(?:terceir[ao]|3[ªº])\b",
        }
        raw = _clean(guide.get("speech_guide"))
        sentences = re.split(r"(?<=[.!?])\s+|<br\s*/?>|\n+|;\s*", raw, flags=re.I)
        selected = [
            sentence.strip() for sentence in sentences
            if re.search(markers[step], sentence, re.I)
            and sum(bool(re.search(pattern, sentence, re.I)) for pattern in markers.values()) == 1
        ]
        defaults = {
            1: "Mary manifesta seu descontentamento e avalia a tentativa de reparação.",
            2: "Mary procura resolver o conflito e retomar a conversa sem presumir perdão.",
            3: "Mary encerra a interação com firmeza, pois não houve reparação suficiente.",
        }
        stage = "Interpretar: " + (" ".join(selected) or defaults[step])
        stage += (" Encerre a interação nesta tentativa." if terminal
                  else " Não encerre nem presuma reconciliação nesta tentativa.")
    reason = _clean(origin.get("conflict_reason"))
    stage += (
        " Comunique o motivo concreto original, sem inventar exigências, "
        "intenções ou novos conflitos. Não exigir desculpas formais. "
        "Não declarar perdão enquanto o LOOP estiver ativo; não negociar "
        "limites como condição de reconciliação."
    )
    if reason:
        stage += " Motivo original (referência, não texto literal): " + reason
    resolved["speech_guide"] = stage
    resolved["emotional_loop_active"] = True
    resolved["emotional_conflict_reason"] = reason
    return resolved


def is_direct_thought_disabled(row: dict | None) -> bool:
    """A célula 'Sem pensamento' desativa o canal de pensamento nesta linha."""
    return (
        isinstance(row, dict)
        and _clean(row.get("thought_guide")).casefold() == "sem pensamento"
    )


def is_automatic_direct_row(row: dict | None) -> bool:
    """Linha automática: Mary conduz sozinha e a linha termina sem resposta do usuário."""
    if not isinstance(row, dict):
        return False
    mode = _clean(row.get("interaction_mode")).casefold()
    return mode in {"automatico", "automático", "automatic", "auto"}


def is_blocked_direct_row(row: dict | None) -> bool:
    """Linha bloqueada: Mary fala primeiro e só depois libera a resposta do usuário."""
    if not isinstance(row, dict):
        return False
    mode = _clean(row.get("interaction_mode")).casefold()
    return mode in {"bloqueado", "bloqueada", "blocked", "mary_first", "mary-first"}


def extract_direct_character_name(row: dict | None, user_text: Any) -> str:
    """Captura nome declarado pelo interlocutor sem depender do modelo."""
    text = _clean(user_text)
    if not text:
        return ""

    patterns = (
        r"\bmeu nome (?:é|e)\s+([A-Za-zÀ-ÖØ-öø-ÿ][A-Za-zÀ-ÖØ-öø-ÿ' -]{1,40})",
        r"\beu sou\s+([A-Za-zÀ-ÖØ-öø-ÿ][A-Za-zÀ-ÖØ-öø-ÿ' -]{1,40})",
        r"\bpode me chamar de\s+([A-Za-zÀ-ÖØ-öø-ÿ][A-Za-zÀ-ÖØ-öø-ÿ' -]{1,40})",
        r"\bme chamo\s+([A-Za-zÀ-ÖØ-öø-ÿ][A-Za-zÀ-ÖØ-öø-ÿ' -]{1,40})",
    )
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.I)
        if match:
            value = _clean(match.group(1))
            value = re.split(r"[,.!?;:\n]", value, maxsplit=1)[0].strip()
            return value[:48]

    guide = _clean((row or {}).get("speech_guide")).casefold()
    words = text.split()
    if "nome" in guide and 1 <= len(words) <= 3:
        candidate = " ".join(words).strip(" .,!?:;")
        if re.fullmatch(r"[A-Za-zÀ-ÖØ-öø-ÿ][A-Za-zÀ-ÖØ-öø-ÿ' -]{1,47}", candidate):
            return candidate

    return ""


DIRECT_CHAPTER_PREFIX = "sheet:"


def parse_direct_script_id(value: Any) -> dict:
    """Interpreta IDs autorais no formato Nome+índice, por exemplo Carona4."""
    script_id = _clean(value)
    match = re.match(r"^(.*?)(\d+)$", script_id)
    if not match or not _clean(match.group(1)):
        return {
            "script_id": script_id,
            "script_name": script_id,
            "script_index": 0,
            "valid": False,
        }
    return {
        "script_id": script_id,
        "script_name": _clean(match.group(1)),
        "script_index": int(match.group(2)),
        "valid": True,
    }


def direct_chapter_id(script_id: Any) -> str:
    value = _clean(script_id)
    return f"{DIRECT_CHAPTER_PREFIX}{value}" if value else ""


def direct_script_id_from_chapter_id(chapter_id: Any) -> str:
    value = _clean(chapter_id)
    if not value.startswith(DIRECT_CHAPTER_PREFIX):
        return ""
    return _clean(value[len(DIRECT_CHAPTER_PREFIX):])


def build_direct_chapter(script_id: Any) -> dict:
    """Cria em memória a configuração de um capítulo descoberto na planilha."""
    parsed = parse_direct_script_id(script_id)
    if not parsed["valid"]:
        raise ValueError(
            f"ID de roteiro direto inválido: {parsed['script_id']!r}. "
            "Use Nome+índice, por exemplo Carona4."
        )

    # Nenhum personagem é imposto pelo número do capítulo.
    # A identidade concreta do interlocutor vem da cena autoral.
    user_role = "PERSONAGEM_DA_CENA"
    temporary_active = True
    present = ["MARY", "PERSONAGEM_DA_CENA"]

    return {
        "title": parsed["script_name"],
        "allowed_roles": [user_role],
        "phase_context": "chapter",
        "script_mode": "direct_sheet",
        "script_worksheet": "MINHA_SUGESTAO",
        "script_name": parsed["script_id"],
        "sheet_script_index": parsed["script_index"],
        "inherit_character": temporary_active,
        "inherit_scene": False,
        "decision_after_turns": 0,
        "choices": [],
        "opening_caption": "",
        "opening_mary": "",
        "model_opening": False,
        "initial_scene": {
            "location": "",
            "time": "",
            "present_characters": present,
            "interaction_mode": "in_person",
            "user_role": user_role,
            "proximity": "",
            "sexual_intensity": "none",
            "mary_immediate_goal": "",
            "mary_action": "",
            "event": "",
            "open_hook": False,
            "hook_resolution": "",
            "temporary_character": {
                "active": temporary_active,
                "name": "Personagem da cena",
                "description": "",
                "relation_to_mary": "",
                "user_can_play": temporary_active,
            },
            "return_anchor": "",
            "scene_changed": True,
            "show_caption": False,
            "scene_caption": "",
            "arc_phase": "opening",
            "resolution_type": "none",
            "resolution_summary": "",
            "start_new_scene": True,
            "turns_in_scene": 0,
            "scene_number": int(parsed["script_index"]),
            "mary_should_initiate": False,
            "user_scene_direction": "",
        },
    }


def load_direct_script_catalog(
    *,
    service_account_info: dict,
    spreadsheet_id: str,
    worksheet_name: str = "MINHA_SUGESTAO",
) -> list[dict]:
    """Descobre os roteiros Nome+índice diretamente da coluna Roteiro."""
    if not service_account_info:
        raise ValueError("service_account_info ausente para catálogo de roteiros")
    if not _clean(spreadsheet_id):
        raise ValueError("spreadsheet_id ausente para catálogo de roteiros")

    values = read_authorial_values(
        service_account_info=service_account_info, spreadsheet_id=_clean(spreadsheet_id),
        worksheet_name=_clean(worksheet_name) or "MINHA_SUGESTAO",
    )
    if not values:
        return []

    header_index = -1
    roteiro_index = -1
    fala_guia_index = -1
    for idx, source in enumerate(values):
        normalized = [_clean(cell).lower() for cell in source]
        if "ordem" in normalized and "roteiro" in normalized:
            header_index = idx
            roteiro_index = normalized.index("roteiro")
            fala_guia_index = (
                normalized.index("fala-guia")
                if "fala-guia" in normalized
                else -1
            )
            break
    if header_index < 0 or roteiro_index < 0:
        raise ValueError("cabeçalho do catálogo de roteiros não encontrado")

    catalog_by_id: dict[str, dict] = {}
    first_seen = 0
    for source_row in values[header_index + 1:]:
        script_id = _clean(
            source_row[roteiro_index] if roteiro_index < len(source_row) else ""
        )
        if not script_id or script_id.casefold() == "conflito":
            continue
        parsed = parse_direct_script_id(script_id)
        if not parsed["valid"]:
            continue
        key = parsed["script_id"].casefold()
        if key not in catalog_by_id:
            first_seen += 1
            catalog_by_id[key] = {
                **parsed,
                "first_seen": first_seen,
                "chapter_id": direct_chapter_id(parsed["script_id"]),
                "row_count": 0,
                "executable_row_count": 0,
            }
        catalog_by_id[key]["row_count"] += 1
        if (
            fala_guia_index >= 0
            and fala_guia_index < len(source_row)
            and _clean(source_row[fala_guia_index])
        ):
            catalog_by_id[key]["executable_row_count"] += 1

    catalog = list(catalog_by_id.values())
    catalog.sort(
        key=lambda item: (
            int(item.get("script_index", 0) or 0),
            int(item.get("first_seen", 0) or 0),
        )
    )

    seen_indexes: dict[int, str] = {}
    for item in catalog:
        index = int(item.get("script_index", 0) or 0)
        previous = seen_indexes.get(index)
        if previous and previous.casefold() != str(item["script_id"]).casefold():
            raise ValueError(
                f"Índice de roteiro duplicado {index}: {previous!r} e {item['script_id']!r}."
            )
        seen_indexes[index] = str(item["script_id"])

    return catalog



def load_direct_info_board(
    *,
    service_account_info: dict,
    spreadsheet_id: str,
    script_name: str,
) -> str:
    """Quadro exclusivamente visual para o jogador; nunca integra prompts."""
    if not service_account_info or not _clean(spreadsheet_id) or not _clean(script_name):
        return ""
    values = read_authorial_values(
        service_account_info=service_account_info, spreadsheet_id=_clean(spreadsheet_id),
        worksheet_name="QUADROS_INFORMATIVOS",
    )
    if not values:
        return ""
    headers = [_clean(x).casefold() for x in values[0]]
    if "roteiro" not in headers or "quadro inicial" not in headers:
        raise ValueError("QUADROS_INFORMATIVOS precisa das colunas ROTEIRO e QUADRO INICIAL")
    script_col, board_col = headers.index("roteiro"), headers.index("quadro inicial")
    for cells in values[1:]:
        if script_col < len(cells) and _clean(cells[script_col]).casefold() == _clean(script_name).casefold():
            return _clean(cells[board_col]) if board_col < len(cells) else ""
    return ""


def next_direct_script(
    catalog: list[dict],
    current_script_id: Any,
) -> dict:
    current = _clean(current_script_id).casefold()
    for index, item in enumerate(catalog):
        if _clean(item.get("script_id")).casefold() != current:
            continue
        if index + 1 < len(catalog):
            return dict(catalog[index + 1])
        return {}
    return {}


def _resolve_placeholders(text: str, *, character_name: str) -> str:
    value = _clean(text)
    name = _clean(character_name)
    if name.lower() in {"", "personal", "personagem", "personagem_da_cena"}:
        name = ""
    value = value.replace("{usuario}", name)
    value = re.sub(r"[ \t]+,", ",", value)
    value = re.sub(r",[ \t]*,", ",", value)
    value = re.sub(r"[ \t]{2,}", " ", value)
    return value.strip(" ,")


def load_direct_script_rows(
    *,
    service_account_info: dict,
    spreadsheet_id: str,
    worksheet_name: str,
    script_name: str,
) -> list[dict]:
    """Lê o roteiro autoral sem reinterpretar ou enriquecer seus campos."""
    if not service_account_info:
        raise ValueError("service_account_info ausente para roteiro direto")
    if not _clean(spreadsheet_id):
        raise ValueError("spreadsheet_id ausente para roteiro direto")

    values = read_authorial_values(
        service_account_info=service_account_info, spreadsheet_id=_clean(spreadsheet_id),
        worksheet_name=_clean(worksheet_name) or "MINHA_SUGESTAO",
    )
    if not values:
        return []

    header_index = -1
    headers: list[str] = []
    for idx, source in enumerate(values):
        normalized = [_clean(cell).lower() for cell in source]
        if "ordem" in normalized and "fala-guia" in normalized:
            header_index = idx
            headers = normalized
            break
    if header_index < 0:
        raise ValueError("cabeçalho do roteiro direto não encontrado")

    rows: list[dict] = []
    emotional_loop_row: dict = {}
    # Only the main sheet opts into the new button-driven engine.
    main_sheet = (_clean(worksheet_name) or "MINHA_SUGESTAO").casefold() == "minha_sugestao"
    authorial_choices = main_sheet and "conflito" in headers
    conflict_owner = False
    for source_row in values[header_index + 1 :]:
        if not any(_clean(cell) for cell in source_row):
            conflict_owner = False
            continue

        record: dict[str, Any] = {}
        for index, header in enumerate(headers):
            key = DIRECT_HEADERS.get(header)
            if key:
                record[key] = _clean(
                    source_row[index] if index < len(source_row) else ""
                )

        source_script = _clean(record.get("script_name")).casefold()
        target_script = _clean(script_name).casefold()
        branch_row = authorial_choices and source_script == "conflito"
        if branch_row:
            if not conflict_owner:
                continue
            record["_conflict_row"] = True
        else:
            conflict_owner = False
            if source_script != target_script:
                continue
            if authorial_choices and _clean(record.get("order")).casefold() != "loop":
                conflict_owner = bool(conflict_button_labels(record))
        if _clean(record.get("order")).casefold() == "loop":
            if authorial_choices:
                continue
            if _clean(record.get("speech_guide")):
                record["order"] = 0
                record["line_id"] = "loop_orgulho_ferido"
                emotional_loop_row = record
            continue  # A linha especial nunca pertence à progressão sequencial.
        try:
            record["order"] = int(float(_clean(record.get("order"))))
        except Exception:
            continue
        if not _clean(record.get("speech_guide")):
            continue

        record["line_id"] = f"linha_{record['order']:02d}"
        if authorial_choices:
            record["_authorial_choices"] = True
            record["interaction_mode"] = "automatico"
            record["hurt_style"] = ""
            record["negative_prompt"] = ""
            record["user_suggestion"] = ""
            # The parent script owns images, memory and the chapter identity.
            record["script_name"] = _clean(script_name)
            if branch_row and conflict_button_labels(record):
                raise ValueError("Uma linha de conflito não pode abrir outra escolha.")
        rows.append(record)

    if not authorial_choices:
        rows.sort(key=lambda item: int(item.get("order", 0) or 0))
    else:
        # Conflict blocks are defined by sheet adjacency, not by global sorting.
        for idx, item in enumerate(rows):
            if conflict_button_labels(item) and (idx + 1 >= len(rows) or not is_conflict_row(rows[idx + 1])):
                raise ValueError(f"Linha {item['order']}: CONFLITO sem bloco consecutivo na segunda coluna.")

    # MINHA_SUGESTAO owns its memory per row, even before the CONFLITO column.
    # Other sheets (including both Telegram flows) keep first-nonempty defaults.
    memory_keys = ("permanent_memory", "physical_memory")
    shared_memory = {} if main_sheet else {
        key: next((_clean(r.get(key)) for r in rows if _clean(r.get(key))), "")
        for key in memory_keys
    }
    # DESCRIÇÃO INICIAL-CENA é exclusivamente local, sem herança.
    # Apenas a PRIMEIRA linha pode oferecer um padrão geral do capítulo.
    # A primeira orientação encontrada em uma linha posterior é local e não
    # pode contaminar linhas anteriores nem outros momentos do roteiro.
    hurt_style_global = _clean(rows[0].get("hurt_style")) if rows else ""
    negative_prompt_global = _clean(rows[0].get("negative_prompt")) if rows else ""
    for item in rows:
        # Each active row owns its authored memory, including conflict alternatives.
        # Empty cells still use the conventional history.
        item.pop("_facts_history_safe", None)
        if main_sheet:
            item["_line_memory"] = True
            for key in memory_keys:
                item[key] = _clean(item.get(key))
        else:
            item.update(shared_memory)
        item["initial_description"] = _clean(item.get("initial_description"))
        # A orientação específica da linha prevalece; a primeira instrução
        # disponível no capítulo é apenas fallback para linhas não preenchidas.
        # Isso permite que a mesma personagem seja contrariada por causas
        # diferentes conforme a missão atual.
        item["hurt_style"] = _clean(item.get("hurt_style")) or hurt_style_global
        item["negative_prompt"] = _clean(item.get("negative_prompt")) or negative_prompt_global
        if emotional_loop_row:
            if main_sheet:
                emotional_loop_row["_line_memory"] = True
            item["_emotional_loop_row"] = dict(emotional_loop_row)

    return rows


def ensure_direct_state(narrative: dict, rows: list[dict]) -> dict:
    state = narrative.get("direct_script")
    if not isinstance(state, dict) or state.get("engine") != "direct_sheet_v1":
        state = {
            "engine": "direct_sheet_v1",
            "index": 0,
            "current_order": int(rows[0].get("order", 0) or 0) if rows else 0,
            "awaiting_reply_order": 0,
            "automatic_emitted_order": 0,
            "completed_orders": [],
            "line_dialogue": [],
            "completed": not bool(rows),
        }
        narrative["direct_script"] = state

    if rows and rows[0].get("_authorial_choices"):
        state["authorial_choices"] = True
        state.setdefault("conflict_mode", False)
        state.setdefault("conflict_ended", False)
        state.setdefault("authorial_decisions", [])
        # Remove legacy emotional flags from the active main-sheet runtime.
        for key in ("direct_hurt_loop", "direct_emotion", "direct_emotional_ending_blocked"):
            narrative.pop(key, None)
        if state.get("awaiting_reply_order"):
            state["automatic_emitted_order"] = int(state["awaiting_reply_order"])
            state["awaiting_reply_order"] = 0
        if state.get("conflict_ended") or state.get("cellular_ended"):
            state.update(index=len(rows), current_order=0, completed=True,
                         automatic_emitted_order=0, awaiting_reply_order=0)
            return state

    if not isinstance(state.get("completed_orders"), list):
        state["completed_orders"] = []
    if not isinstance(state.get("line_dialogue"), list):
        state["line_dialogue"] = []
    state["automatic_emitted_order"] = max(
        0, int(state.get("automatic_emitted_order", 0) or 0)
    )

    completed = sorted({
        int(value)
        for value in state.get("completed_orders", [])
        if str(value).strip()
    })
    state["completed_orders"] = completed

    index = max(0, int(state.get("index", 0) or 0))
    awaiting_order = int(state.get("awaiting_reply_order", 0) or 0)
    current_order = int(state.get("current_order", 0) or 0)
    # A inserção de uma linha desloca índices antigos. Reancore pelo número
    # de ORDEM da linha ativa antes de consultar a posição armazenada.
    anchor_order = awaiting_order or current_order
    if anchor_order and anchor_order not in completed:
        index = next(
            (
                idx for idx, item in enumerate(rows)
                if int(item.get("order", 0) or 0) == anchor_order
            ),
            index,
        )
    while (
        index < len(rows)
        and int(rows[index].get("order", 0) or 0) in completed
    ):
        index += 1

    state["index"] = min(index, len(rows))
    state["awaiting_reply_order"] = max(
        0, int(state.get("awaiting_reply_order", 0) or 0)
    )

    if state["index"] >= len(rows):
        state["current_order"] = 0
        state["completed"] = True
    else:
        current_order = int(rows[state["index"]].get("order", 0) or 0)
        if current_order in completed:
            raise RuntimeError(
                "direct_script inválido: tentativa de regressão para linha já concluída"
            )
        state["current_order"] = current_order
        state["completed"] = bool(state.get("completed", False)) and not rows

    return state


def end_after_cellular_refusal(state: dict, rows: list[dict]) -> None:
    """Terminal marker survives resuming or appending rows, without storing the chat."""
    state.update(cellular_ended=True, index=len(rows), completed=True, current_order=0,
                 automatic_emitted_order=0, awaiting_reply_order=0, line_dialogue=[])


def register_direct_user_reply(
    state: dict,
    rows: list[dict],
    user_text: str,
    scene_direction: str = "",
) -> dict:
    """Uma fala ou encenação nova do usuário encerra a linha emitida por Mary."""
    before = deepcopy(state)
    awaiting = int(state.get("awaiting_reply_order", 0) or 0)
    if awaiting and (_clean(user_text) or _clean(scene_direction)):
        completed = {
            int(value)
            for value in (state.get("completed_orders", []) or [])
            if str(value).strip()
        }
        completed.add(awaiting)
        state["completed_orders"] = sorted(completed)
        state["awaiting_reply_order"] = 0
        state["line_dialogue"] = []
        # O índice persistido pode estar defasado após inserções de linhas
        # na planilha. Avance pela ORDEM concluída, nunca por index + 1.
        state["index"] = next(
            (
                idx for idx, item in enumerate(rows)
                if int(item.get("order", 0) or 0) > awaiting
                and int(item.get("order", 0) or 0) not in completed
            ),
            len(rows),
        )
        if state["index"] >= len(rows):
            state["current_order"] = 0
            state["completed"] = True
        else:
            state["current_order"] = int(rows[state["index"]].get("order", 0) or 0)

    return {"state_before": before, "state_after": deepcopy(state)}


def current_direct_row(rows: list[dict], state: dict) -> dict:
    if not rows or bool(state.get("completed", False)):
        return {}
    index = max(0, min(int(state.get("index", 0) or 0), len(rows) - 1))
    row = dict(rows[index])
    if state.get("authorial_choices"):
        if is_conflict_row(row) != bool(state.get("conflict_mode")):
            raise RuntimeError("Cursor incompatível com a rota escolhida. Reinicie o capítulo.")
        decisions = state.get("authorial_decisions") or []
        if decisions and int(decisions[-1].get("target_order") or 0) == int(row.get("order") or 0):
            label = _clean(decisions[-1].get("label"))
            row["initial_description"] = (_clean(row.get("initial_description")) +
                "\nDecisão narrativa já tomada pelo jogador: " + label +
                ". É contexto confirmado, não fala literal do usuário nem nova escolha.").strip()
    return row


def mark_direct_line_emitted(
    state: dict,
    row: dict,
    rows: list[dict] | None = None,
) -> None:
    order = int(row.get("order", 0) or 0)
    if not order:
        return

    last_order = 0
    if rows:
        last_order = max(int(item.get("order", 0) or 0) for item in rows)

    if is_automatic_direct_row(row):
        # A resposta pertence à própria linha automática. Ela só será
        # consumida quando o jogador clicar Prosseguir depois de vê-la.
        # Não emita outra resposta nem crie turno intermediário nesse clique.
        state["automatic_emitted_order"] = order
        state["awaiting_reply_order"] = 0
        state["current_order"] = order
        state["completed"] = False
        state["line_dialogue"] = []
        return

    if last_order and order == last_order:
        completed = {
            int(value)
            for value in (state.get("completed_orders", []) or [])
            if str(value).strip()
        }
        completed.add(order)
        state["completed_orders"] = sorted(completed)
        state["awaiting_reply_order"] = 0
        state["current_order"] = 0
        state["index"] = len(rows)
        state["completed"] = True
        state["line_dialogue"] = []
        return

    state["awaiting_reply_order"] = order
    state["current_order"] = order


def advance_emitted_automatic_line(
    state: dict, rows: list[dict], *, choice: str = "", expected_labels: tuple[str, str] | None = None
) -> bool:
    """Prosseguir depois da resposta automática só move o cursor; não gera turno."""
    order = int(state.get("automatic_emitted_order", 0) or 0)
    if not order or not rows:
        return False

    index = next(
        (idx for idx, item in enumerate(rows)
         if int(item.get("order", 0) or 0) == order),
        None,
    )
    if index is None:
        raise RuntimeError(
            f"Linha automática {order} não encontrada na versão atual do roteiro."
        )
    if state.get("authorial_choices") or rows[index].get("_authorial_choices"):
        return _advance_authorial_choice(state, rows, index, choice, expected_labels)
    completed = {
        int(value) for value in (state.get("completed_orders", []) or [])
        if str(value).strip()
    }
    completed.add(order)
    state["completed_orders"] = sorted(completed)
    state["automatic_emitted_order"] = 0
    state["awaiting_reply_order"] = 0
    state["line_dialogue"] = []
    state["index"] = next(
        (idx for idx, item in enumerate(rows)
         if int(item.get("order", 0) or 0) > order
         and int(item.get("order", 0) or 0) not in completed),
        len(rows),
    )
    state["completed"] = state["index"] >= len(rows)
    state["current_order"] = (
        int(rows[state["index"]].get("order", 0) or 0)
        if not state["completed"] else 0
    )
    return True


def _advance_authorial_choice(state: dict, rows: list[dict], index: int,
                              choice: str, expected_labels: tuple[str, str] | None) -> bool:
    row = rows[index]
    order = int(row["order"])
    labels = conflict_button_labels(row)
    active = bool(state.get("conflict_mode"))
    if is_conflict_row(row) != active:
        raise RuntimeError("Linha incompatível com a rota escolhida.")
    if sum(int(item["order"]) == order for item in rows) != 1:
        raise ValueError(f"ORDEM duplicada: {order}. Corrija a planilha antes de avançar.")
    if labels != expected_labels:
        raise ValueError("As opções da linha mudaram. Atualize a página e escolha novamente.")
    if labels and choice not in {"main", "conflict"}:
        raise ValueError("Selecione um dos dois botões autorais.")
    if not labels and choice:
        raise ValueError("Esta linha não possui escolha.")
    target = index + 1
    enter_conflict = bool(labels and choice == "conflict")
    if labels and (target >= len(rows) or not is_conflict_row(rows[target])):
        raise ValueError("Bloco de conflito ausente após a escolha.")
    if labels and choice == "main":
        while target < len(rows) and is_conflict_row(rows[target]):
            target += 1
    next_active = active or enter_conflict
    terminal = next_active and (target >= len(rows) or not is_conflict_row(rows[target]))
    if not next_active and target < len(rows) and is_conflict_row(rows[target]):
        raise ValueError("Bloco de conflito sem escolha imediatamente anterior.")
    if terminal:
        target = len(rows)
    target_order = int(rows[target]["order"]) if target < len(rows) else 0
    if target_order and (target_order <= order or
                         sum(int(item["order"]) == target_order for item in rows) != 1):
        raise ValueError(f"ORDEM inválida ou duplicada: {target_order}. Corrija a planilha.")
    if target_order in (state.get("completed_orders") or []):
        raise RuntimeError("A progressão não pode voltar a uma linha concluída.")
    completed = set(state.get("completed_orders") or [])
    completed.add(order)
    if labels:
        state.setdefault("authorial_decisions", []).append({
            "order": order, "route": choice,
            "label": labels[0 if choice == "main" else 1],
            "target_order": target_order,
        })
    state.update(authorial_choices=True, conflict_mode=next_active,
                 conflict_ended=terminal, completed_orders=sorted(completed),
                 automatic_emitted_order=0, awaiting_reply_order=0, line_dialogue=[],
                 index=target, current_order=target_order, completed=target >= len(rows))
    return True


def record_direct_line_turn(
    state: dict,
    *,
    user_text: str,
    mary_text: str,
) -> None:
    """Guarda somente a conversa ocorrida enquanto a linha atual permanece ativa."""
    dialogue = state.get("line_dialogue")
    if not isinstance(dialogue, list):
        dialogue = []
        state["line_dialogue"] = dialogue
    if _clean(user_text):
        dialogue.append({"role": "user", "content": _clean(user_text)})
    if _clean(mary_text):
        dialogue.append({"role": "assistant", "content": _clean(mary_text)})
    # Evita crescimento ilimitado em linhas excepcionalmente longas.
    if len(dialogue) > 12:
        state["line_dialogue"] = dialogue[-12:]


def direct_script_ready_for_choice(state: dict) -> bool:
    return bool(state.get("completed", False))




# Marcações sonoras inline usam §SOM§ no próprio texto da FALA-GUIA.
# O detector não interpreta parênteses nem altera o texto autoral.
_INLINE_SOUND_RE = re.compile(r"§([^§\r\n]{1,80})§")


def inline_sounds_from_guide(speech_guide: str) -> list[str]:
    """Retorna sons na ordem autoral, sem o delimitador e sem duplicatas."""
    found: list[str] = []
    for match in _INLINE_SOUND_RE.finditer(str(speech_guide or "")):
        sound = match.group(1).strip()
        if sound and sound.casefold() not in {item.casefold() for item in found}:
            found.append(sound)
    return found


def direct_line_correction_prompt(row: dict, evaluation: dict) -> str:
    """Corrige só a lacuna apontada, preservando personalidade, continuidade e espontaneidade."""
    guide = _clean(row.get("speech_guide"))
    missing = _clean(evaluation.get("missing"))
    elements = evaluation.get("elements", [])
    user_obligation = evaluation.get("user_obligation", {})
    unmet = [
        _clean(item.get("requirement"))
        for item in elements
        if isinstance(item, dict)
        and not bool(item.get("found", False))
        and _clean(item.get("requirement"))
    ]
    if isinstance(user_obligation, dict) and bool(user_obligation.get("exists", False)) and not bool(user_obligation.get("satisfied", False)):
        user_requirement = _clean(user_obligation.get("requirement")) or "responder diretamente à fala atual do usuário"
        unmet.insert(0, user_requirement)
    detail = "; ".join(unmet) or missing or "as obrigações do turno"
    return (
        "CORREÇÃO CIRÚRGICA DA MESMA LINHA. Preserve personalidade, continuidade e espontaneidade. "
        "A primeira resposta pode conter partes naturais e válidas: não reinicie tudo do zero e não reescreva "
        "o que já funciona sem necessidade. Faça a menor alteração necessária para acrescentar os elementos ausentes. "
        f"Elementos ainda não satisfeitos: {detail}. "
        f"A FALA-GUIA continua sendo: {guide}. "
        "Se a lacuna for uma obrigação conversacional trazida pelo usuário, responda primeiro a ela de forma natural; use as memórias autoritativas quando a obrigação for factual. "
        "Preserve obrigações IMEDIATAS explícitas da FALA-GUIA, mas nunca insira uma pergunta, uma história ou fala de personagem secundário apenas para cumprir uma sugestão opcional. "
        "Reaja ao significado da fala atual do usuário sem repeti-la ou parafraseá-la mecanicamente. "
        "Não copie literalmente a FALA-GUIA se puder cumprir a mesma intenção com naturalidade. "
        "Não invente fatos, dados, ações ou informações para compensar a falha. "
        "Não explique a correção. Preserve os canais que já estão coerentes. "
        "[PENSAMENTO] é opcional e pode expressar emoções, dúvidas ou conflitos internos sem gerar ação ou fala; "
        "não o acrescente apenas para completar o formato."
    )


def authorial_facts_enabled(row: dict) -> bool:
    """Use the active route's authored facts on every populated automatic row."""
    return bool(row.get("_authorial_choices")
                and is_automatic_direct_row(row) and _clean(row.get("relevant_facts")))


def authorial_prompt_history(row: dict, messages: list[dict] | None) -> list[dict]:
    """Only last published exchange in the facts pilot; never mutate history."""
    history = list(messages or [])
    if not authorial_facts_enabled(row):
        return history
    for i in range(len(history) - 1, -1, -1):
        msg = history[i]
        if isinstance(msg, dict) and msg.get("role") == "assistant" and _clean(msg.get("content")):
            start = i - 1 if i > 0 and isinstance(history[i - 1], dict) and history[i - 1].get("role") == "user" else i
            return history[start:]
    return history[-1:]


def authorial_facts_prompt(row: dict) -> str:
    facts = _clean(row.get("relevant_facts"))
    if not facts:
        return ""
    return (
        "\n\nFATOS_RELEVANTES — MEMÓRIA AUTORAL ACUMULADA\n" + facts
        + "\nSão fatos e intenções estabelecidos antes da linha atual. "
        "Respeite quem conhece cada informação; intenções não são ações realizadas. "
        "Use como memória, não como missão, sem repetir nem antecipar acontecimentos. "
        "Esta célula pertence exclusivamente ao percurso autoral ativo; "
        "não importe acontecimentos de escolhas alternativas não executadas."
    )


def build_isolated_scene_messages(*, row, recent_messages=None, user_text="", user_scene_direction="",
                                  active_interlocutor="", character_name="", handoff_text=""):
    """Positive allowlist. Never pass the complete row, interpretation or verbal candidate."""
    automatic = is_automatic_direct_row(row)
    context = {
        "descricao_guia": _clean(row.get("action_guide")),
        "pensamento_guia": "" if is_direct_thought_disabled(row) else _clean(row.get("thought_guide")),
        "sem_pensamento": is_direct_thought_disabled(row),
        "estilo": _clean(row.get("style")),
        "limites_negativos": _clean(row.get("negative_prompt")),
        "contexto_inicial": _clean(row.get("initial_description")),
        "ambiente": _clean(row.get("instant_memory")),
        "memoria_global": _clean(row.get("permanent_memory")),
        "memoria_fisica": _clean(row.get("physical_memory")),
        "fatos_anteriores": _clean(row.get("relevant_facts")),
        "conversa_publicada": authorial_prompt_history(row, recent_messages),
        "transicao_anterior": _clean(handoff_text),
        "entrada_real": "" if automatic or is_blocked_direct_row(row) else _clean(user_text),
        "encenacao_real": "" if automatic or is_blocked_direct_row(row) else _clean(user_scene_direction),
        "interlocutor": _clean(active_interlocutor),
        "personagem_usuario": _clean(character_name),
        "modo_automatico": automatic,
    }
    if row.get("_line_memory"):
        for key in ("memoria_global", "memoria_fisica"):
            if not context[key]:
                del context[key]
    # Revelation policies may themselves spell out a future secret. They remain
    # with the verbal writer and director, not the isolated scene generator.
    contract = (
        "Gere exclusivamente [AÇÃO] e [PENSAMENTO], nesta ordem, em português. "
        "A DESCRIÇÃO-GUIA é soberana para a cena física: execute todos os acontecimentos "
        "imediatos autorizados, inclusive de personagens secundários e sujeitos coletivos no modo automático. "
        "Preserve o agente correto. Diferencie acontecimentos obrigatórios de orientações interpretativas: escolha gestos, expressões e detalhes locais coerentes para realizar a intenção, sem criar novos acontecimentos relevantes nem converter intenções anteriores em fatos. "
        "Em modo manual/bloqueado não execute ações nem decisões pelo personagem do usuário. "
        "Contexto e ambiente não criam novas missões; não repita ações passadas. Respeite os limites negativos; eles são restrições, não fatos consumados. "
        "Humanizer de cena: use linguagem concreta, ritmo e extensão proporcionais à intenção autoral; explore linguagem corporal e detalhes expressivos com função narrativa, sem ornamentação gratuita. "
        "Humanizer de pensamento: voz interior íntima, natural e própria do personagem presente cuja perspectiva melhor serve à cena, respeitando perspectiva explicitamente indicada. Guia dirigido orienta conteúdo; instrução interpretativa orienta intenção; guia vazio permite pensamento espontâneo opcional. Use apenas fatos já perceptíveis; não invente antecedentes, duração passada ou confidências, nem antecipe diálogo. "
        "Não escreva falas, sons de diálogo, nem marque [FALA]. "
        "Quando a descrição-guia determinar acontecimentos físicos imediatos, [AÇÃO] é obrigatória; nunca a substitua pelo pensamento. Gere no máximo um bloco de cada canal, sem repetir texto. Se não houver acontecimento físico a executar, omita [AÇÃO]; se ambos os canais não se aplicarem, devolva [AÇÃO] vazio. "
        "Nunca escreva pensamento se sem_pensamento for verdadeiro. "
        "A saída contém apenas os canais finais com conteúdo narrativo real; não copie instruções, "
        "exemplos, títulos de contexto, nomes de campos ou textos de preenchimento."
    )
    # Technical request only: no new participant or turn in the story.
    return [
        {"role": "system", "content": contract},
        {"role": "user", "content": "Gere agora a cena desta linha.\n\nCONTEXTO ISOLADO\n"
         + json.dumps(context, ensure_ascii=False, default=str)},
    ]


def build_direct_writer_prompt(
    *,
    row: dict,
    all_rows: list[dict] | None = None,
    recent_messages: list[dict] | None = None,
    user_text: str,
    user_scene_direction: str = "",
    interpretation: dict | None = None,
    previous_mary_text: str = "",
    previous_conversation_state: dict | None = None,
    active_interlocutor: str = "",
    character_name: str = "",
    handoff_text: str = "",
    speech_only: bool = False,
) -> str:
    """Prompt direto: conversa real + roteiro completo + linha ativa + cânone."""
    if not row:
        return (
            "VOCÊ É MARY.\n"
            "O roteiro deste capítulo terminou. Responda naturalmente apenas ao último usuário, "
            "sem iniciar nova etapa narrativa.\n\n"
            "FALA ATUAL DO USUÁRIO\n"
            f"{_clean(user_text) or '(sem fala verbal)'}\n\n"
            "FORMATO PADRÃO\n[FALA] fala de Mary. Outros canais somente se necessários."
        )

    interpretation = interpretation if isinstance(interpretation, dict) else {}
    automatic_line = is_automatic_direct_row(row)
    blocked_line = is_blocked_direct_row(row)
    active_order = int(row.get("order", 0) or 0)
    speech_guide = _resolve_placeholders(
        row.get("speech_guide", ""),
        character_name=character_name,
    )
    interpret_match = re.fullmatch(r"interpretar(?:\s*:\s*(.*))?", speech_guide.strip(), flags=re.I | re.S)
    interpret_mode = bool(interpret_match)
    interpret_direction = (interpret_match.group(1) or "").strip() if interpret_match else ""
    action_guide = _clean(row.get("action_guide"))
    thought_disabled = is_direct_thought_disabled(row)
    thought_guide = "" if thought_disabled else _clean(row.get("thought_guide"))
    inline_sounds = inline_sounds_from_guide(speech_guide)
    authored_speakers = authored_dialogue_speakers(speech_guide)
    user_character = _clean(character_name) or _clean(active_interlocutor)
    required_speakers = required_dialogue_speakers(
        speech_guide, automatic=automatic_line, user_character=user_character,
    )
    # FALA GRAVADA é transcrição reservada para o futuro módulo de voz.
    # Não deve ser interpretada como onomatopeia ou instrução do Redator.

    conversation_lines: list[str] = []
    for message in authorial_prompt_history(row, recent_messages):
        if not isinstance(message, dict):
            continue
        role = _clean(message.get("role")).lower()
        content = _clean(message.get("content"))
        if not content:
            continue
        speaker = "MARY" if role == "assistant" else "USUÁRIO"
        conversation_lines.append(f"{speaker}: {content}")
    conversation_text = "\n".join(conversation_lines) or "(primeiro turno do capítulo)"

    obligation = interpretation.get("user_obligation", {})
    if not isinstance(obligation, dict):
        obligation = {}
    semantic_support = "\n".join(
        [
            "Relação com o turno anterior: " + (
                _clean(interpretation.get("relation_to_previous")) or "(não determinada)"
            ),
            "Movimento atual do usuário: " + (
                _clean(interpretation.get("move")) or "(não determinado)"
            ),
            "Significado: " + (
                _clean(interpretation.get("literal_meaning"))
                or _clean(interpretation.get("user_meaning"))
                or "(não determinado)"
            ),
            "Obrigação direta: " + (
                _clean(obligation.get("requirement"))
                if obligation.get("exists")
                else "(nenhuma detectada)"
            ),
        ]
    )

    return (
        "VOCÊ É MARY.\n"
        "Converse como uma mulher real vivendo esta cena. Sua prioridade é compreender e continuar "
        "a CONVERSA REAL, não recitar o roteiro nem obedecer mecanicamente a palavras isoladas.\n\n"

        + ("\n\n".join(
            label + "\n" + _clean(row.get(key))
            for key, label in (("permanent_memory", "MEMÓRIA PERMANENTE DA LINHA"),
                               ("physical_memory", "MEMÓRIA FÍSICA DOS PERSONAGENS DA LINHA"))
            if _clean(row.get(key))
        ) if row.get("_line_memory") else (
            "==================================================\n"
            "CÂNONE GLOBAL — FATOS DUROS\n"
            "==================================================\n"
            + (_clean(row.get("permanent_memory")) or "(não informado)")
            + "\n\nMEMÓRIA FÍSICA DE MARY\n"
            + (_clean(row.get("physical_memory")) or "(não informada)")
        ))
        + ("\n\nMEMÓRIA CONTEXTUAL DA LINHA ATUAL\n"
           + _clean(row.get("initial_description"))
           + "\nUse estes fatos e conhecimentos seletivamente, sem obrigação de verbalizá-los ou transformá-los em ações. Preserve os fatos estabelecidos; não invente circunstâncias relevantes do passado."
           if _clean(row.get("initial_description")) else "")
        + (authorial_facts_prompt(row) if authorial_facts_enabled(row) else "")
        + "\n\nREGRA DE REVELAÇÃO DA LINHA ATUAL\n"
        + (_clean(row.get("revelation_policy")) or "(sem restrição autoral específica)")
        + "\n\nIMPORTANTE SOBRE REVELAÇÃO\n"
        "A memória contextual pode conter fatos que Mary conhece. "
        "Conhecer um fato NÃO significa estar autorizada a verbalizá-lo agora. "
        "A REGRA DE REVELAÇÃO DA LINHA ATUAL define a fronteira do que pode ou não pode ser dito neste turno. "
        "Se o usuário perguntar diretamente por algo marcado como NÃO PODE, Mary deve reagir à pergunta sem mentir, sem inventar e sem revelar o conteúdo reservado; "
        "ela pode hesitar, pedir um instante, dizer que vai contar ou preparar a revelação de modo natural.\n"
        + "\nINTERLOCUTOR ATIVO\n"
        + (_clean(active_interlocutor) or "(não especificado)")
        + "\n\nESTADO FÍSICO/LOCAL ATUAL\n"
        + (_clean(row.get("instant_memory")) or "(não informado)")
        + "\n\n"

        "==================================================\n"
        + ("ÚLTIMA INTERAÇÃO PUBLICADA — CONTINUIDADE\n" if authorial_facts_enabled(row)
           else "CONVERSA REAL — FONTE PRINCIPAL DE CONTINUIDADE\n")
        + "==================================================\n"
        + conversation_text
        + "\n\n"
        + (
            "TRANSIÇÃO DO CAPÍTULO ANTERIOR — CONTEXTO, NÃO NOVA MISSÃO\n"
            + _clean(handoff_text)
            + "\nUse apenas para continuar os fatos e responder à última fala quando pertinente. "
            "A transição não é uma nova intervenção do usuário, não exige repetir falas "
            "nem autoriza antecipar ações. A linha ativa e a conversa atual determinam "
            "o que fazer; prevalecem fatos confirmados e limites de REVELACAO.\n\n"
            if _clean(handoff_text) and _clean(handoff_text) != "(nenhum)"
            else ""
        )
        + (
            "CONTINUAÇÃO AUTOMÁTICA\n"
            "O usuário NÃO falou neste turno. O botão Prosseguir apenas autorizou a sequência. "
            "Esta linha é conduzida pelo roteiro sem nova fala do usuário. Mary realiza as "
            "ações da DESCRIÇÃO-GUIA e a direção da FALA-GUIA, com PENSAMENTO-GUIA "
            "e ESTILO/ATITUDE definidos pela planilha. Pode conversar e atuar com outros "
            "personagens presentes, conforme a missão da linha, sem esperar resposta "
            "do usuário. 'Prosseguir' é somente um controle. "
            "A autorização para interpretar o personagem do usuário vale exclusivamente "
            "para suas participações nominais na FALA-GUIA desta linha. "
            "Quando a missão terminar em pedido ou pergunta, não invente a reação do destinatário, "
            "salvo quando sua participação estiver expressamente prevista na sequência autoral. "
            "Não execute acontecimentos de linhas futuras.\n\n"
            if automatic_line
            else (
                "INICIATIVA DE MARY\n"
                "O usuário NÃO falou neste turno. Mary deve iniciar esta linha dirigindo-se naturalmente ao interlocutor conforme a FALA-GUIA. "
                "Depois dessa fala, pare e aguarde a resposta do usuário; não execute a próxima linha.\n\n"
                if blocked_line
                else (
                "DIREÇÃO/ENCENAÇÃO ATUAL DO USUÁRIO:\n"
                + (_clean(user_scene_direction) or "(nenhuma)")
                + "\n\nFALA VERBAL ATUAL DO USUÁRIO:\n"
                + (_clean(user_text) or "(sem fala verbal)")
                + "\n\n"
                "Leia a entrada atual como continuação causal da conversa acima. Preserve a diferença entre encenação e fala, mas use ambas para compreender o sentido completo do turno. "
                "Perguntas, provocações, ironias, confirmações, recusas e brincadeiras devem ser respondidas pelo sentido, "
                "não espelhadas nem devolvidas mecanicamente.\n\n"
                )
            )
        )
        + "==================================================\n"
        "APOIO SEMÂNTICO — SECUNDÁRIO, NÃO SUBSTITUI A CONVERSA\n"
        "==================================================\n"
        + semantic_support
        + "\n\n"
        "Se este apoio parecer incompatível com a conversa real, confie primeiro na conversa real e nos fatos duros.\n\n"

        "==================================================\n"
        "LINHA ATIVA AGORA\n"
        "==================================================\n"
        f"Ordem: {active_order}\n"
        "Fala-guia: " + ("Interpretar (modo técnico)" if interpret_mode else (speech_guide or "(nenhuma)")) + "\n"
        + "EXECUÇÃO DA LINHA: cumpra obrigações explícitas; 'pode' e 'se fizer sentido' não impõem ações. "
        + (
            "No modo automático, execute as participações nominais expressamente autorizadas. "
            "Não atribua ao usuário real as falas geradas pelo roteiro.\n"
            if automatic_line else
            "No modo manual ou bloqueado, preserve o controle exclusivo do personagem do usuário. "
            "Personagens secundários podem participar quando a cena pedir.\n"
        )

        + ("Direção autoral desta linha: " + interpret_direction + "\n" if interpret_direction else "")
        + ("PERSONAGEM SOB CONTROLE EXCLUSIVO DO USUÁRIO: " + user_character + "\n"
           if not automatic_line and user_character else "")
        + (
            "SEQUÊNCIA VERBAL AUTORAL: " + (" → ".join(required_speakers) or "(nenhuma fala delegada)") + "\n"
            "Humanizer verbal: trate texto dirigido como referência autoral e instrução interpretativa como intenção a realizar, sem verbalizar instruções. Preserve frases explicitamente exigidas, humor, vocabulário próprio e ritmo natural. Interprete cada chamada Interpretar Nome: como um movimento verbal independente do personagem, "
            "seguindo a ordem autoral. Desenvolva cada participação naturalmente, considerando os acontecimentos "
            "e as falas que a precedem. Identifique cada movimento em [FALA] com Nome:, inclusive nomes repetidos.\n"
            if authored_speakers else ""
        )
        + (
            "Dentro de uma mesma participação, use quantos parágrafos forem naturais, sem repetir o nome. "
            "Se a orientação pedir improvisação, desenvolva a fala com palavras próprias, respeitando "
            "os fatos conhecidos e a missão da posição. Não verbalize instruções editoriais.\n"
            if row.get("_authorial_choices") and automatic_line and authored_speakers else ""
        )
        + (
            "Cada linha representa um segmento de uma conversa contínua. "
            "Encerre o diálogo na última participação autoral. "
            "O contexto inicial e os acontecimentos anteriores fornecem o conhecimento já disponível. "
            "A FALA-GUIA é uma sequência de acontecimentos, não uma memória: cada personagem só pode reagir "
            "a uma informação nova depois da participação que a revela. Antes disso, pode suspeitar, "
            "perguntar ou formular hipóteses, mas não tratar essa informação como conhecida. "
            "O PENSAMENTO inicial obedece à mesma ordem.\n"
            if row.get("_authorial_choices") and automatic_line and authored_speakers else ""
        )
        + (
            "SONS AUTORAIS INLINE — prioridade da FALA-GUIA: "
            + ", ".join(inline_sounds) + "\n"
            "Trechos delimitados por § são sons, não falas para copiar como instruções. "
            "Ao executar o acontecimento correspondente, reproduza exatamente o som escrito "
            "dentro de §, sem os símbolos §, na mesma sequência e junto ao evento que o produz. "
            "Não os mova para o fim, não os repita, não invente sons adicionais nem os "
            "atribua a outro personagem. Não transforme o som isolado em [AÇÃO]; "
            "quando for vocalização, apresente-o no canal [FALA] pertinente. "
            "Se a ação for condicional e não acontecer, não force sua execução só para produzir o som.\n"
            if inline_sounds else ""
        )
        + ("Descrição-guia: " + action_guide + "\n" if action_guide else "")
        + ("Pensamento-guia: SEM PENSAMENTO — não gere [PENSAMENTO] nesta linha.\n"
           if thought_disabled else ("Pensamento-guia: " + thought_guide + "\n" if thought_guide else ""))
        + "Estilo/atitude: " + (_clean(row.get("style")) or "natural") + "\n"
        "Revelação permitida nesta linha: " + (_clean(row.get("revelation_policy")) or "(sem restrição autoral específica)") + "\n\n"

        "CONTINUIDADE E AUTORIA: responda à entrada real; a linha ativa determina a missão "
        "e os três guias determinam cada canal. A memória preserva fatos, não cria tarefas. "
        "Não antecipe linhas nem ultrapasse REVELACAO. "
        + (
            "Em linha automática, interprete o personagem do usuário somente se e na medida em que "
            "a FALA-GUIA autorizar nominalmente sua participação.\n\n"
            if automatic_line else
            "Em linha manual ou bloqueada, não escreva falas, decisões ou ações pelo personagem "
            "do usuário; em linha bloqueada, Mary toma a iniciativa.\n\n"
        )
        + ("CANAIS: emita somente [FALA], com Nome: em cada participação. Não gere ação, pensamento ou rubrica narrativa; propostas e intenções continuam verbais. Sons autorais permanecem na posição indicada. " if speech_only else "CANAIS: [FALA] contém diálogo; identifique cada personagem que fale com Nome:. "
        "[AÇÃO] realiza a missão da DESCRIÇÃO-GUIA com detalhes expressivos locais coerentes, sem acrescentar acontecimentos relevantes, "
        "além de transições indispensáveis ou ações explicitamente realizadas na FALA-GUIA. "
        "Pedido, convite, proposta, promessa, plano ou intenção verbal NÃO autorizam execução física nem preparação para ela. "
        "Não converta fatos de ambientação em descrição gratuita. Não duplique em [AÇÃO] acontecimentos já expressos na fala ou no som. "
        "Evite microgestos, adjetivos de clima, sensações, explicações e ações futuras. "
        "Intercale apenas ações indispensáveis no instante em que ocorrem; encerre na fronteira autoral. "
        + ("Nesta linha [PENSAMENTO] está DESATIVADO; emita somente os canais aplicáveis. "
           if thought_disabled else
           "[PENSAMENTO] é opcional, em primeira pessoa, orientado pelo PENSAMENTO-GUIA ou espontâneo quando vazio, na perspectiva de personagem presente e compatível com a autoria; "
           "pode conter emoções, dúvidas, memórias e conflitos sem produzir ação ou fala. ")
        + ("" if thought_disabled else
           "Quando apresentado no início da resposta, retrata o instante ANTES das falas e ações novas "
           "deste turno: não narre como já ocorrida a reação posterior de Silvia, uma decisão ainda "
           "não tomada ou acontecimentos que só serão revelados ao longo desta mesma resposta. ")
        + "Não misture os canais. Repita [FALA] ou [AÇÃO] sempre que alternar entre eles; "
        "não escreva fala de personagem dentro de [AÇÃO].")
    )


def build_direct_correction_messages(
    *, row: dict, candidate: str, instructions: str,
    recent_messages: list[dict] | None = None, user_text: str = "",
    user_scene_direction: str = "", interpretation: dict | None = None,
    previous_mary_text: str = "", previous_conversation_state: dict | None = None,
    active_interlocutor: str = "", character_name: str = "",
    handoff_text: str = "", telegram: bool = False,
) -> list[dict]:
    """Compact repair contract; expand conversation for nonstructural failures.

    Never truncate authorial guides or memories. No extra LLM call, no future rows.
    The normal director still validates the recomposed candidate.
    """
    interpretation = interpretation if isinstance(interpretation, dict) else {}
    # Only known local structure failures use the short history. Unknown or
    # semantic failures retain the complete history supplied to the first writer.
    structural = any(marker in instructions.casefold() for marker in (
        "participações ausentes", "ordem esperada:", "produza fala verbal limpa",
    )) and not any(marker in instructions.casefold() for marker in (
        "contradição", "revelação violada", "incoerência", "antecipação",
        "conversation_consistency", "hard_contradiction", "revelation_violation",
    ))
    history = [
        {"role": m["role"], "content": _clean(m.get("content"))}
        for m in authorial_prompt_history(row, recent_messages) if isinstance(m, dict)
        and m.get("role") in {"assistant", "user"} and _clean(m.get("content"))
    ]
    # Keep the last complete exchange, not just an isolated assistant answer.
    if structural:
        last_assistant = next((i for i in range(len(history)-1, -1, -1)
                               if history[i]["role"] == "assistant"), None)
        if last_assistant is not None:
            start = last_assistant
            if start > 0 and history[start-1]["role"] == "user":
                start -= 1
            history = history[start:]
        else:
            history = history[-2:]
    automatic = is_automatic_direct_row(row)
    blocked = is_blocked_direct_row(row)
    speech_guide = _resolve_placeholders(row.get("speech_guide", ""), character_name=character_name)
    speakers = required_dialogue_speakers(speech_guide, automatic=automatic,
                                         user_character=character_name or active_interlocutor)
    guides = {}
    for key, label in (
        ("action_guide", "DESCRIÇÃO-GUIA"), ("thought_guide", "PENSAMENTO-GUIA"),
        ("style", "TOM/ATITUDE"), ("instant_memory", "MEMÓRIA INSTANTÂNEA-LOCAL"),
        ("permanent_memory", "MEMÓRIA PERMANENTE-GLOBAL"), ("physical_memory", "MEMÓRIA FÍSICA-GLOBAL"),
        ("initial_description", "DESCRIÇÃO INICIAL-CENA"), ("objective", "OBJETIVO ATUAL"),
        ("current_goal", "OBJETIVO ATUAL"), ("interlocutor_direction", "DIREÇÃO DOS INTERLOCUTORES"),
        ("revelation_policy", "REVELAÇÃO"), ("negative_prompt", "PROMPT NEGATIVO"),
        ("hurt_style", "ORGULHO FERIDO"), ("conflict_reason", "MOTIVO DO CONFLITO"),
        ("wardrobe", "VESTIMENTA"), ("physical_action", "ENCENAÇÃO FÍSICA"),
        ("recent_memory", "MEMÓRIA RECENTE"),
    ):
        value = _clean(row.get(key))
        if value:
            guides[label] = value
    if authorial_facts_enabled(row):
        guides["FATOS_RELEVANTES"] = _clean(row.get("relevant_facts"))
    guides["FALA-GUIA"] = speech_guide
    guides["SEQUÊNCIA VERBAL AUTORAL"] = speakers
    guides["MODO"] = "automático" if automatic else ("bloqueado" if blocked else "manual")
    support = {k: interpretation[k] for k in (
        "relation_to_previous", "move", "literal_meaning", "user_meaning",
        "user_obligation", "recent_user_facts", "emotional_status",
    ) if k in interpretation}
    payload = {
        "linha_autoral": guides,
        "interlocutor": active_interlocutor,
        "personagem_do_usuario": character_name,
        "conversa_publicada": history,
        "fala_atual_usuario": "" if automatic or blocked else user_text,
        "encenacao_atual_usuario": "" if automatic or blocked else user_scene_direction,
        "apoio_semantico": support,
    }
    if previous_mary_text and not any(m["role"] == "assistant" and m["content"] == previous_mary_text.strip() for m in history):
        payload["ultima_fala_publicada"] = previous_mary_text
    if previous_conversation_state:
        payload["estado_conversacional"] = previous_conversation_state
    if handoff_text and handoff_text != "(nenhum)":
        payload["transicao_anterior"] = handoff_text
    contract = (
        "Você é o Redator corretivo de Mary. Corrija a candidata, não crie outro turno. "
        "Preserve as partes coerentes e a voz natural dos personagens. Os guias são soberanos; "
        "memórias e conversa publicada são contexto, não novas tarefas. FATOS_RELEVANTES, quando presente, "
        "é memória anterior à linha: preserve quem conhece cada fato e não trate intenções como ações realizadas. "
        "Apoio semântico é secundário. Descrição-guia limita a missão física, mas permite detalhes expressivos locais coerentes e execução criativa das intenções. Preserve a perspectiva e a voz interior do personagem; não invente antecedentes. Propostas, planos e pedidos não autorizam execução ou preparação física. Evite duplicar fala em ação. "
        "A candidata não é fato publicado. Não invente fatos, nem antecipe linhas ou conhecimento: "
        "a FALA-GUIA é sequência temporal; cada personagem só conhece uma informação após sua revelação. "
        "Respeite REVELAÇÃO, PROMPT NEGATIVO, limites físicos e emocionais. "
        "Identifique cada participação com Nome:, inclusive nomes repetidos, na ordem autoral. "
        "Não funda nem acrescente participações. Pare na última participação autoral quando aplicável. "
        "Em modo automático, interprete o personagem do usuário apenas nas participações nominais autorizadas; "
        "em modo manual/bloqueado, não invente fala, ação ou decisão dele. "
        "Prosseguir é controle, não fala. Mantenha os sons delimitados por § exatamente no evento previsto, "
        "sem os delimitadores. Não misture [AÇÃO], [FALA], [PENSAMENTO]. "
        "Pensamento inicial não conhece fatos revelados posteriormente; respeite SEM PENSAMENTO. "
        "Responda à manifestação real do usuário, sem espelhá-la."
    )
    if telegram:
        contract += (" Canal Telegram: somente a fala verbal de Mary será enviada; "
                     "sem narração de gestos, digitação ou aplicativo, nem resposta inventada do destinatário.")
    return [
        {"role": "system", "content": contract + "\n\nCONTEXTO CORRETIVO\n" + json.dumps(payload, ensure_ascii=False, default=str)},
        {"role": "assistant", "content": candidate},
        {"role": "system", "content": instructions},
    ]

