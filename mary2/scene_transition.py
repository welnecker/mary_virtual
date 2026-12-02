"""Cabeçalhos autorais de transição: apresentação determinística, sem LLM."""
import re

# Convenção: TEMPO — LOCAL: descrição. Aceita também hífen simples.
# Um marcador temporal explícito evita interpretar hífens de prosa como títulos.
_TIME = re.compile(
    r"^(?:na\s+|no\s+|ao\s+|às?\s+)?(?:"
    r"manhã|tarde|noite|madrugada|meio-dia|meia-noite|"
    r"dia\s+seguinte|outro\s+dia|"
    r"domingo|segunda(?:-feira)?|terça(?:-feira)?|quarta(?:-feira)?|"
    r"quinta(?:-feira)?|sexta(?:-feira)?|sábado|"
    r"(?:alguns?\s+|poucos?\s+)?(?:minutos?|horas?|dias?)\s+depois|"
    r"\d{1,2}(?:h\d{0,2}|:\d{2}|\s+horas?))\b",
    re.IGNORECASE,
)
_SEP = r"(?:\s*[—–]\s*|\s*-\s*)"


def transition_heading(description):
    """Extrai somente um cabeçalho explícito; não infere mudanças na prosa."""
    text = str(description or "").strip().split("\n", 1)[0]
    if not _TIME.match(text):
        return ""
    # Horário HH:MM não é o separador do cabeçalho.
    match = re.match(r"^(.{1,75}?)(?:\s*[—–]\s*|\s+-\s+)([^:]{1,120}):\s*(\S.*)$", text)
    if match is None:
        match = re.match(r"^(.{1,75}?)-([^:]{1,120}):\s*(\S.*)$", text)
    if match is None:
        # Compatibilidade: TEMPO - LOCAL - descrição (separadores com espaços).
        match = re.match(r"^(.{1,75}?)\s+[-—–]\s+(.{1,120}?)\s+[-—–]\s+(\S.*)$", text)
    if match is None:
        return ""
    when, where, _body = (part.strip() for part in match.groups())
    # Não separar o hífen interno de segunda-feira, meio-dia etc.
    if where.casefold().startswith(("feira ", "dia ", "noite ")):
        return ""
    if not when or not where or not _TIME.match(when):
        return ""
    return f"{when} — {where}"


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
