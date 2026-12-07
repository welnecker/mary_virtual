from __future__ import annotations

import json
import re
import time
from copy import deepcopy
from typing import Any

import gspread

from openrouter_client import chat


def normalize_dialogue_name(name: str) -> str:
    """Chave de comparação nominal, independente de caixa e espaços."""
    return " ".join(str(name or "").split()).casefold()


def authored_dialogue_speakers(speech_guide: str) -> list[str]:
    """Reconhece exclusivamente Interpretar Nome:, preservando ordem e repetições."""
    guide = re.sub(r"<br\s*/?>", "\n", str(speech_guide or ""), flags=re.I)
    # Letras Unicode, nomes compostos, hífens e apóstrofos.
    word = r"[^\W\d_]+(?:[-’'][^\W\d_]+)*"
    pattern = rf"^[ \t]*Interpretar[ \t]+({word}(?:[ \t]+{word})*)[ \t]*:"
    return [" ".join(match.group(1).split())
            for match in re.finditer(pattern, guide, flags=re.I | re.M)]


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
