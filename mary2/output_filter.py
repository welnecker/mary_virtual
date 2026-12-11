from __future__ import annotations

import re


_THOUGHT_RE = re.compile(
    r"\[(?:PENSAMENTO|INTEN(?:C|Ç)(?:A|Ã)O)\]\s*(.*?)(?=\s*\[FALA\]|$)",
    flags=re.I | re.S,
)
_SPEECH_RE = re.compile(
    r"\[FALA\]\s*(.*?)(?=\s*\[(?:PENSAMENTO|INTEN(?:C|Ç)(?:A|Ã)O)\]|$)",
    flags=re.I | re.S,
)



_COMPONENT_RE = re.compile(r"\[(FALA|PENSAMENTO|AÇÃO|ACAO)\]", flags=re.I)
# Recupera falas nominais que o modelo deixou indevidamente no fim de [AÇÃO].
# Restringe ao início de linha, para não converter menções narrativas em fala.
_DIALOGUE_LINE_RE = re.compile(
    r"(?m)^(?:[A-ZÀ-Ý][a-zà-ÿ]{1,29}(?: [A-ZÀ-Ý][a-zà-ÿ]{1,29}){0,2}):[ \t]*"
)



def parse_mary_segments(text: str) -> list[tuple[str, str]]:
    """Extrai blocos opcionais sem perder acoes nem exigir pensamento.

    Mantem compatibilidade com respostas antigas sem marcadores.
    """
    # O modelo pode ecoar §SOM§; estes símbolos são marcadores editoriais,
    # não fazem parte do texto exibido nem do conteúdo enviado ao Diretor.
    value = re.sub(r"§([^§\r\n]{1,80})§", r"\1", str(text or "")).strip()
    markers = list(_COMPONENT_RE.finditer(value))
    if not markers:
        return [("speech", value)] if value else []
    segments = []
    # Se o modelo usou canais explícitos, qualquer prefácio fora deles
    # é metatexto não confiável (instruções ecoadas, comentários técnicos).
    # Nunca o converta automaticamente em FALA. A compatibilidade legada
    # continua restrita a respostas inteiramente SEM marcadores (acima).
    for index, marker in enumerate(markers):
        end = markers[index + 1].start() if index + 1 < len(markers) else len(value)
        text_part = value[marker.end():end].strip()
        kind = marker.group(1).upper()
        key = "speech" if kind == "FALA" else "thought" if kind == "PENSAMENTO" else "action"
        if not text_part:
            continue
        if key == "action":
            # Ex.: [AÇÃO] Mary se levanta...\nMary: Oi, vocês podem ajudar?
            # O último turno é fala, embora o modelo tenha omitido [FALA].
            # Não apague o bloco físico e não publique diálogos na caixa de ação.
            speaker_start = _DIALOGUE_LINE_RE.search(text_part)
            if speaker_start:
                action_text = text_part[:speaker_start.start()].strip()
                dialogue_text = text_part[speaker_start.start():].strip()
                if action_text:
                    segments.append(("action", action_text))
                if dialogue_text:
                    segments.append(("speech", dialogue_text))
                continue
        segments.append((key, text_part))
    return segments


def parse_mary_components(text: str) -> dict[str, str]:
    segments = parse_mary_segments(text)
    return {key: "\n".join(value for channel, value in segments if channel == key).strip()
            for key in ("speech", "thought", "action")}


# A cena isolada tem protocolo estrito; o parser legado continua flexível.
_SCENE_MARKER_RE = re.compile(r"(?im)^[ \t]*\[(AÇÃO|ACAO|PENSAMENTO|FALA)\][ \t]*:?[ \t]*")
_SCENE_PLACEHOLDERS = {
    "action": {"descrição breve", "descricao breve"},
    "thought": {"pensamento em primeira pessoa"},
}
_SCENE_META_RE = re.compile(
    r"(?im)^\s*(?:exemplo\s*:|contexto isolado\b|correção local de formato\b|"
    r"gere (?:exclusivamente|somente|\[)|não escreva falas\b|"
    r"(?:a )?descrição-guia (?:é soberana|determina)\b|"
    r"pensamento em primeira pessoa segue\b|nunca escreva pensamento\b|"
    r"sem_pensamento\b|revise somente os canais\b|"
    r"confira (?:integralmente os guias|a descrição-guia)\b)"
)


def parse_isolated_scene(text: str, *, thought_disabled: bool = False) -> dict[str, str]:
    """Remove only exact placeholders; reject ambiguous or echoed protocol."""
    raw = str(text or "").strip()
    parts = {"action": "", "thought": "", "speech": ""}
    markers = list(_SCENE_MARKER_RE.finditer(raw))
    if not markers:
        if raw:
            parts["_issue"] = "Resposta descritiva sem canais válidos."
        return parts
    prefix = raw[:markers[0].start()].strip()
    # Permit the observed example preamble only if its first two blocks
    # are exact placeholders and a real pair follows.
    placeholder_example = False
    seen = {"action": [], "thought": [], "speech": []}
    removed = []
    for index, marker in enumerate(markers):
        end = markers[index + 1].start() if index + 1 < len(markers) else len(raw)
        value = raw[marker.end():end].strip()
        kind = marker.group(1).upper()
        channel = "speech" if kind == "FALA" else "thought" if kind == "PENSAMENTO" else "action"
        if _COMPONENT_RE.search(value) or _SCENE_META_RE.search(value):
            parts["_issue"] = "Instrução ou marcador interno ecoado na cena isolada."
        if channel == "speech":
            parts["_issue"] = "O canal descritivo retornou fala indevida."
        if not value:
            continue
        if value.casefold().rstrip(".").strip() in _SCENE_PLACEHOLDERS.get(channel, set()):
            removed.append((index, channel))
            continue
        if _DIALOGUE_LINE_RE.search(value):
            parts["_issue"] = "O canal descritivo retornou fala indevida."
        if channel == "thought" and thought_disabled:
            continue
        normalized = re.sub(r"\s+", " ", value).strip()
        if normalized not in [re.sub(r"\s+", " ", v).strip() for v in seen[channel]]:
            seen[channel].append(value)
    placeholder_example = (
        removed[:2] == [(0, "action"), (1, "thought")]
        and len(markers) >= 4 and bool(seen["action"]) and bool(seen["thought"])
        and bool(re.search(r"(?i)\bexemplo\s*:\s*$", prefix))
        and not _COMPONENT_RE.search(prefix)
        and not _SCENE_META_RE.search(re.sub(r"(?i)exemplo\s*:\s*$", "", prefix))
    )
    if prefix and not placeholder_example:
        parts["_issue"] = "Prefácio ou instrução fora dos canais descritivos."
    for channel, values in seen.items():
        if len(values) > 1:
            parts["_issue"] = "Blocos descritivos distintos e duplicados."
        parts[channel] = values[0] if values else ""
    if removed and not (parts["action"] or parts["thought"]):
        parts["_issue"] = "A cena contém apenas placeholders de formato."
    return parts


def isolated_scene_issue(parts: dict, *, action_required: bool) -> str:
    if parts.get("_issue"):
        return parts["_issue"]
    if parts.get("speech"):
        return "O canal descritivo retornou fala indevida."
    if action_required and not parts.get("action", "").strip():
        return "Falta [AÇÃO] correspondente à DESCRIÇÃO-GUIA."
    return ""


def render_mary_segments(segments) -> str:
    labels = {"action": "AÇÃO", "speech": "FALA", "thought": "PENSAMENTO"}
    return "\n\n".join(f"[{labels[channel]}]\n{value}" for channel, value in segments if value)


def trim_ordered_speech_tail(raw: str, trimmed: str) -> str:
    """Preserve segments up to the first excess utterance, including prior actions."""
    full = parse_mary_components(raw)["speech"]
    if trimmed == full or not trimmed or not full.startswith(trimmed):
        return raw
    remaining = len(trimmed)
    result = []
    seen_speech = False
    for channel, value in parse_mary_segments(raw):
        if channel != "speech":
            result.append((channel, value))
            continue
        if seen_speech:
            remaining -= 1
        seen_speech = True
        if remaining <= 0:
            break
        if remaining < len(value):
            result.append((channel, value[:remaining].rstrip()))
            break
        result.append((channel, value))
        remaining -= len(value)
    return render_mary_segments(result)



def parse_mary_response(text: str) -> tuple[str, str]:
    """Separa pensamento privado curto da fala audível de Mary."""
    value = str(text or "").strip()
    if not value:
        return "", ""

    thought_match = _THOUGHT_RE.search(value)
    speech_match = _SPEECH_RE.search(value)

    intent = thought_match.group(1).strip() if thought_match else ""
    speech = speech_match.group(1).strip() if speech_match else value

    # Nunca deixa tags de protocolo ou pensamento vazarem para a interface.
    speech = re.sub(
        r"\s*\[(?:PENSAMENTO|INTEN(?:C|Ç)(?:A|Ã)O)\].*$",
        "",
        speech,
        flags=re.I | re.S,
    )
    speech = re.sub(
        r"^\s*\[(?:PENSAMENTO|INTEN(?:C|Ç)(?:A|Ã)O|FALA)\]\s*",
        "",
        speech,
        flags=re.I,
    )
    intent = re.sub(r"\s+", " ", intent).strip()

    # Preserve o pensamento integral, inclusive quebras de linha.
    # A apresentação visual não deve truncar o texto usado na auditoria.
    if intent:
        intent = intent.strip()

    return intent, speech


def sanitize_mary_output(text: str) -> str:
    """Remove rubricas narrativas para manter o balão apenas com fala."""
    value = str(text or "").strip()
    if not value:
        return value

    value = re.sub(r"\([^()]*\)", "", value, flags=re.S)
    # O Diretor é o único responsável por rubricas/ações. Remove ações
    # narradas pelo modelo de diálogo entre asteriscos para evitar duplicidade.
    # Remove somente rubricas entre asteriscos simples. Preserve **negrito**.
    value = re.sub(r"(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)", "", value, flags=re.S)
    value = re.sub(r"\n{3,}", "\n\n", value)

    lines = [line.rstrip() for line in value.splitlines()]
    return "\n".join(lines).strip()



_ACTION_LINE_PATTERNS = [
    r"^\s*Mary\s+(?:se\s+)?(?:encolhe|levanta|senta|caminha|anda|pega|segura|olha|vira|deita|aproxima|afasta|sorri|ri|suspira|chora|treme|hesita|fica|permanece)\b",
    r"^\s*(?:Ela|Mary)\s+[^\n]{0,80}\b(?:olhos?|voz|mãos?|rosto|corpo)\b",

    r"^\s*(?:eu\s+)?(?:me\s+)?levanto\b",
    r"^\s*(?:eu\s+)?sento\b",
    r"^\s*(?:eu\s+)?me\s+sento\b",
    r"^\s*(?:eu\s+)?caminho\b",
    r"^\s*(?:eu\s+)?ando\b",
    r"^\s*(?:eu\s+)?pego\b",
    r"^\s*(?:eu\s+)?agarro\b",
    r"^\s*(?:eu\s+)?seguro\b",
    r"^\s*(?:eu\s+)?olho\s+(?:para|pra)\b",
    r"^\s*(?:eu\s+)?viro\b",
    r"^\s*(?:eu\s+)?me\s+viro\b",
    r"^\s*(?:eu\s+)?deito\b",
    r"^\s*(?:eu\s+)?me\s+deito\b",
    r"^\s*(?:eu\s+)?aproximo\b",
    r"^\s*(?:eu\s+)?me\s+aproximo\b",
    r"^\s*(?:eu\s+)?afasto\b",
    r"^\s*(?:eu\s+)?me\s+afasto\b",
    r"^\s*(?:eu\s+)?fico\s+(?:olhando|parada|quieta|em silêncio)\b",
    r"^\s*não\s+me\s+mexo\b",
]


def looks_like_action_narration(text: str) -> bool:
    """Retorna True somente quando a saída é essencialmente rubrica, não fala."""
    value = str(text or "").strip()
    if not value:
        return False

    # Não remova markdown de ênfase aqui. A fala pode conter **negrito**.
    # Rubricas entre asteriscos simples já são removidas por sanitize_mary_output.
    cleaned = sanitize_mary_output(value).strip()
    if not cleaned:
        return True

    meaningful_lines = [
        raw_line.strip(" —-\t")
        for raw_line in cleaned.splitlines()
        if raw_line.strip(" —-\t")
    ]
    if not meaningful_lines:
        return True

    action_lines = 0
    for line in meaningful_lines:
        if any(re.search(pattern, line, flags=re.I) for pattern in _ACTION_LINE_PATTERNS):
            action_lines += 1

    return action_lines == len(meaningful_lines)


# Nomes de personagens são detectados apenas como rótulos de fala.
# O formatador não muda o texto armazenado, nem o contrato do Redator.
_DIALOGUE_SPEAKER_RE = re.compile(
    r"(?P<name>[A-ZÀ-ÖØ-Þ][a-zà-öø-ÿ]{1,29}(?:[ ]+[A-ZÀ-ÖØ-Þ][a-zà-öø-ÿ]{1,29}){0,2}):(?=\s|$)"
)


def format_dialogue_paragraphs(text: str) -> str:
    """Agrupa falas por personagem apenas na apresentação em Markdown.

    Preserva o conteúdo e parágrafos autorais; aceita 'Silvia: ... Mary: ...'
    mesmo quando ambos vieram dentro de um único bloco [FALA].
    """
    value = str(text or "").strip()
    if not value:
        return ""

    speakers = []
    for match in _DIALOGUE_SPEAKER_RE.finditer(value):
        prefix = value[:match.start()]
        # Não elimina quebras de linha antes de testar o início de uma fala.
        # Evita tomar 'Exemplo:' ou um nome no meio da frase por personagem.
        if not prefix.strip() or prefix.rstrip(" \t").endswith((".", "!", "?", "…", "\n")):
            speakers.append(match)

    if not speakers:
        return _format_dialogue_body(value)

    paragraphs = []
    before = value[:speakers[0].start()].strip()
    if before:
        paragraphs.append(_format_dialogue_body(before))

    for i, speaker in enumerate(speakers):
        end = speakers[i + 1].start() if i + 1 < len(speakers) else len(value)
        body = value[speaker.end():end].strip()
        name = speaker.group("name")
        if body:
            paragraphs.append(f"**{name}:** " + _format_dialogue_body(body))
        else:
            paragraphs.append(f"**{name}:**")

    return "\n\n".join(part for part in paragraphs if part)


def _format_dialogue_body(text: str) -> str:
    """Mantém quebras explícitas e acrescenta respiro a blocos muito longos."""
    sections = re.split(r"\n[ \t]*\n+", str(text or "").strip())
    result = []
    for section in sections:
        section = section.strip()
        if not section:
            continue
        sentences = [
            part.strip()
            for part in re.split(r"(?<=[.!?…])\s+", section)
            if part.strip()
        ]
        if len(sentences) <= 2 and len(section) <= 180:
            result.append(section)
            continue
        current = []
        size = 0
        for sentence in sentences:
            projected = size + (1 if current else 0) + len(sentence)
            if current and (len(current) >= 2 or projected > 180):
                result.append(" ".join(current))
                current = [sentence]
                size = len(sentence)
            else:
                current.append(sentence)
                size = projected
        if current:
            result.append(" ".join(current))
    return "\n\n".join(result)


_INTERNAL_TURN_RE = re.compile(
    r"(?im)^\s*#\s*turno\s+d[oa]\s+(?:usu[aá]ri[oa]|assistente|mary)\s*:"
)
_INTERNAL_ECHO_RE = re.compile(
    r"(?im)^\s*(?:guardrails do runtime|corre[cç][aã]o interna da linha|"
    r"corre[cç][aã]o de formato|resposta anterior)\s*:"
)


def direct_output_issue(raw: str) -> str:
    """Reject protocol text before parsing it as legacy dialogue."""
    if not str(raw or "").strip():
        return "Resposta vazia."
    if _INTERNAL_TURN_RE.search(raw) or _INTERNAL_ECHO_RE.search(raw):
        return "Marcador interno ou instrução ecoada na resposta."
    parts = parse_mary_components(raw)
    if not (parts["action"] or parts["thought"]) and parts["speech"].casefold() in {"prosseguir", "prosseguir."}:
        return "Comando de navegação no lugar da atuação."
    return ""
