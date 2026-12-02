"""Cabeçalhos autorais de transição: apresentação determinística, sem LLM."""
import re

# Dois-pontos internos de horários (19:00, 07:30) não delimitam cabeçalhos.
_DELIMITER = re.compile(r"(?<!\d):|:(?!\d)")
_LEGACY = re.compile(r"^(.+?)\s+[-—–]\s+(.+?)\s+[-—–]\s+(\S.*)$")


def transition_heading(description):
    """Tudo antes do primeiro dois-pontos autoral é o cabeçalho.
    
    Sem vocabulário obrigatório. Preserva a grafia escrita pelo autor.
    O formato anterior com dois travessões espaçados continua aceito.
    """
    text = str(description or "").strip()
    first_line = text.split("\n", 1)[0]
    match = _DELIMITER.search(first_line)
    if match:
        heading = first_line[:match.start()].strip()
        body = text[match.end():].strip()
        return heading if heading and body else ""
    # Compatibilidade com TEMPO - LOCAL - descrição.
    legacy = _LEGACY.fullmatch(first_line)
    if legacy:
        return f"{legacy.group(1).strip()} — {legacy.group(2).strip()}"
    return ""


def new_transition_heading(row, records, chapter_instance_id):
    """Emite uma vez por linha/instância; rollback remove o registro junto."""
    if not row or row.get("line_id") == "loop_orgulho_ferido":
        return ""
    order = int(row.get("order") or 0)
    if order <= 0:
        return ""
    heading = transition_heading(row.get("action_guide"))
    if not heading:
        return ""
    for record in records:
        if (str(record.get("chapter_instance_id") or "") == str(chapter_instance_id or "")
                and int(record.get("image_order") or 0) == order
                and heading in str(record.get("caption") or "").splitlines()):
            return ""
    return heading
