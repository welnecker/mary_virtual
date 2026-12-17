"""Decisões puras de conversa. O adaptador confirma o turno após entregar a fala."""
from dataclasses import dataclass

INTENTS = ("ACEITE", "INTERACAO", "POSTERGACAO", "RECUSA_DEFINITIVA")


def dynamic(row):
    return str(row.get("interaction_mode") or "").strip().casefold() in ("dinamico", "dinâmico")


def validate_script(rows):
    for index, row in enumerate(rows):
        if not dynamic(row):
            continue
        if index != len(rows) - 1:
            raise ValueError("A linha dinâmica deve ser a última linha executável.")
        if not str(row.get("interlocutor_direction") or "").strip():
            raise ValueError("Informe o objetivo em DIREÇÃO DOS INTERLOCUTORES.")


@dataclass(frozen=True)
class Decision:
    replies: int
    delays: int
    result: str

    @property
    def status(self):
        if self.result == "EM_ANDAMENTO":
            return "active"
        return "declined" if self.result == "RECUSA_DEFINITIVA" else "approved"


def decide(intent, replies=0, delays=0, *, max_replies=6, max_delays=3):
    if intent not in INTENTS:
        raise ValueError("Classificação de intenção ausente ou inválida.")
    replies += 1
    delays += int(intent == "POSTERGACAO")
    if intent in ("ACEITE", "RECUSA_DEFINITIVA"):
        result = intent
    elif replies >= max_replies or delays >= max_delays:
        result = "INDECISAO_FINAL"
    else:
        result = "EM_ANDAMENTO"
    return Decision(replies, delays, result)


def dialogue_turn(row, decision):
    """Compartilha a mesma missão com redação, validação e correção."""
    instructions = {
        "ACEITE": "Reconheça a confirmação e se despeça sem repetir o pedido.",
        "RECUSA_DEFINITIVA": "Respeite a recusa e se despeça sem insistir nem pressupor aceite.",
        "INDECISAO_FINAL": "Encerre agora conforme a orientação autoral para indecisão. "
                           "Deixe a possibilidade em aberto sem nova pergunta nem supor uma confirmação.",
        "EM_ANDAMENTO": "Responda ao conteúdo real. Varie a abordagem sem repetir cobranças. "
                        "Não se despeça nem antecipe o desfecho.",
    }
    guide = row["speech_guide"] if decision.status == "active" else ""
    return dict(row, speech_guide=(
        "Interpretar: " + guide + "\nContexto e objetivo autoral: " + row["interlocutor_direction"]
        + f"\nTurno {decision.replies}, postergações {decision.delays}. "
        + "Prevalece a missão deste turno. Execute somente esta orientação: "
        + instructions[decision.result]
    ))
