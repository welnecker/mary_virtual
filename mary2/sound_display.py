"""Destaque visual de sons autorais, sem alterar a fala ou chamar LLM."""
import html
import re


def sound_spans(text, sounds):
    """Localiza somente sons previstos na FALA-GUIA, sem casar partes de palavras."""
    value = str(text or "")
    terms = sorted({str(s).strip() for s in (sounds or []) if str(s).strip()},
                   key=lambda s: (-len(s), s.casefold()))
    if not terms:
        return []
    patterns = [r"(?<!\w)" + re.escape(term) + r"(?!\w)" for term in terms]
    return [(m.start(), m.end()) for m in re.finditer("|".join(patterns), value, re.I)]


def format_sound_markdown(text, sounds):
    value = str(text or "")
    for start, end in reversed(sound_spans(value, sounds)):
        # Evita aninhar uma ênfase já presente.
        if (start and value[start - 1] == "*") or (end < len(value) and value[end] == "*"):
            continue
        sound = re.sub(r"([\\*_`\[\]<>])", r"\\\1", value[start:end])
        value = value[:start] + "***" + sound + "***" + value[end:]
    return value


def format_sound_html(text, sounds):
    value = str(text or "")
    pieces = []
    cursor = 0
    for start, end in sound_spans(value, sounds):
        pieces.append(html.escape(value[cursor:start]))
        pieces.append("<b><i>" + html.escape(value[start:end]) + "</i></b>")
        cursor = end
    pieces.append(html.escape(value[cursor:]))
    return "".join(pieces)


def telegram_sound_entities(text, sounds):
    """Bot API usa offsets e comprimentos UTF-16, inclusive depois de emojis."""
    value = str(text or "")
    entities = []
    for start, end in sound_spans(value, sounds):
        offset = len(value[:start].encode("utf-16-le")) // 2
        length = len(value[start:end].encode("utf-16-le")) // 2
        for kind in ("bold", "italic"):
            entities.append({"type": kind, "offset": offset, "length": length})
    return entities
