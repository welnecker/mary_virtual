"""Editorial state and sheet contract — no Streamlit or network dependencies."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from copy import deepcopy
from uuid import uuid4

HEADERS = (
    "Ordem", "Roteiro", "descrição-guia", "Pensamento-guia", "Fala-guia",
    "Estilo / atitude", "FALA GRAVADA", "Orgulho ferido", "PROSSEGUIR",
    "CONFLITO", "REVELACAO", "MEMÓRIA INSTANTÂNEA-LOCAL", "FATOS_RELEVANTES",
    "MEMÓRIA PERMANENTE-GLOBAL", "MEMÓRIA FÍSICA-GLOBAL", "DESCRIÇÃO INICIAL-CENA",
    "PROMPT NEGATIVO", "DIREÇÃO DOS INTERLOCUTORES", "SUGESTAO", "TELEGRAM",
)
CONTEXT_FIELDS = {
    "style": HEADERS[5], "instant_memory": HEADERS[11],
    "relevant_facts": HEADERS[12], "initial_description": HEADERS[15],
    "permanent_memory": HEADERS[13], "physical_memory": HEADERS[14],
}
CONTROLS = {
    "recorded_speech": 6, "hurt_style": 7, "interaction_mode": 8,
    "conflict_choice": 9, "revelation_policy": 10, "negative_prompt": 16,
    "interlocutor_direction": 17, "user_suggestion": 18, "telegram_script": 19,
}
CHANNELS = ("action", "thought", "speech")
VARIANT_HEADERS = ("ROTEIRO", "ORDEM", "ROTA", "LINE_ID", "GRUPO", "SEGMENTO",
                   "VARIANTE", "TEXTO", "APROVADO", "CONTEXTO_SHA256")


def new_project():
    return {"schema": 1, "script": "", "route": "principal", "order": 1,
            "context": dict.fromkeys(CONTEXT_FIELDS, ""), "controls": {"interaction_mode": "automatico"},
            "include_memory": {"permanent_memory": True, "physical_memory": True},
            "required_channels": dict.fromkeys(CHANNELS, True),
            "brief": "", "plan": None, "parts": dict.fromkeys(CHANNELS, ""),
            "line_id": uuid4().hex, "history": [], "variants": [], "review": None,
            "next_context": None, "versions": []}


def digest(obj):
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def effective_context(p):
    context = dict(p["context"])
    for key, included in p["include_memory"].items():
        if not included and key in ("permanent_memory", "physical_memory"):
            context[key] = ""
    return context


def input_digest(p):
    return digest({**{k: p[k] for k in ("script", "route", "order", "line_id", "controls", "brief")},
                   "context": effective_context(p), "required_channels": required_channels(p)})


def required_channels(p):
    # Old projects inherit the safe default: all three channels.
    return {k: bool(p.get("required_channels", {}).get(k, True)) for k in CHANNELS}


def validate_parts(p):
    enabled = required_channels(p)
    if not any(enabled.values()):
        raise ValueError("Ative pelo menos um segmento.")
    names = {"action": "descrição", "thought": "pensamento", "speech": "falas"}
    for k in CHANNELS:
        text = str(p["parts"].get(k, "")).strip()
        placeholder = text.casefold().rstrip(".") in {"sem pensamento", "sem descrição", "sem ação", "sem fala", "sem falas", "nenhum", "nenhuma"}
        if enabled[k] and (not text or placeholder):
            raise ValueError("Segmento obrigatório ausente: " + names[k] + ".")
        if not enabled[k] and text:
            raise ValueError("Segmento desativado deve permanecer vazio: " + names[k] + ".")


def candidate_digest(p):
    return digest({"input": input_digest(p), "plan": p["plan"], "parts": p["parts"]})


def check_plan(p):
    if not p["plan"] or p["plan"].get("input_digest") != input_digest(p):
        raise ValueError("Os subsídios mudaram. Gere novamente a interação antes de validar.")


def review_ok(p):
    try:
        validate_parts(p)
    except ValueError:
        return False
    return bool(p["review"] and p["review"].get("ok") is True
                and p["review"].get("digest") == candidate_digest(p))


def set_parts(p, parts):
    old = deepcopy(p["parts"])
    new = {k: str(parts.get(k, "")).strip() for k in CHANNELS}
    if old != new:
        if any(old.values()):
            p["versions"].append(old)
        p["parts"] = new
        p["review"] = None
        p["next_context"] = None


def named_guide(speech):
    """Encode final named moves in the current authorial-guide syntax."""
    lines = []
    for line in speech.splitlines():
        line = line.strip()
        if not line:
            continue
        if not re.match(r"^[^\W\d_][\wÀ-ÿ ’'-]*(?: [\wÀ-ÿ’'-]+)*:\s*\S", line):
            raise ValueError("Cada fala precisa de Nome: texto em uma linha própria.")
        lines.append("Interpretar " + line)
    return "\n".join(lines)


def sheet_row(p):
    validate_parts(p)
    row = [""] * len(HEADERS)
    row[:6] = [str(p["order"]), p["script"], p["parts"]["action"],
               p["parts"]["thought"] or "Sem pensamento", named_guide(p["parts"]["speech"]),
               p["context"]["style"]]
    for k, i in CONTROLS.items():
        row[i] = p["controls"].get(k, "")
    for k, i in (("instant_memory", 11), ("relevant_facts", 12), ("permanent_memory", 13),
                 ("physical_memory", 14), ("initial_description", 15)):
        row[i] = effective_context(p)[k]
    return row


def tsv(rows):
    # Prevent spreadsheet formula evaluation. Preserve multiline values with TSV quoting.
    def literal(v):
        s = str(v)
        return "'" + s if s.lstrip().startswith(("=", "+", "-", "@")) else s
    out = io.StringIO(newline="")
    csv.writer(out, delimiter="\t", lineterminator="\n").writerows(
        [[literal(v) for v in row] for row in rows])
    return out.getvalue()


def approve_variant(p):
    if not review_ok(p):
        raise ValueError("Valide a versão atual antes de salvar uma variante.")
    signature = candidate_digest(p)
    if any(v["digest"] == signature for v in p["variants"]):
        raise ValueError("Esta versão já está no banco de variantes.")
    p["variants"].append({"digest": signature, "input_digest": input_digest(p),
                          "script": p["script"], "route": p["route"], "order": p["order"],
                          "line_id": p["line_id"], "group": uuid4().hex, "parts": deepcopy(p["parts"])})


def variant_rows(p):
    return [[v["script"], v["order"], v["route"], v["line_id"], v["group"], key,
             v["group"] + ":" + key, v["parts"][key], "SIM", v["input_digest"]]
            for v in p["variants"] for key in CHANNELS]


def advance(p, next_context):
    check_plan(p)
    if not review_ok(p):
        raise ValueError("A interação precisa de validação aprovada.")
    if not p["script"].strip():
        raise ValueError("Informe o roteiro.")
    if any(h["script"] == p["script"] and h["route"] == p["route"] and h["order"] == p["order"]
           for h in p["history"]):
        raise ValueError("Já existe uma linha aprovada com essa identificação.")
    snapshot = {k: deepcopy(p[k]) for k in ("script", "route", "order", "line_id", "brief", "context",
                                           "controls", "parts", "plan", "review", "include_memory", "required_channels")}
    snapshot["row"] = sheet_row(p)
    p["history"].append(snapshot)
    # Permanent facts and initial scene are not silently overwritten.
    for key in ("instant_memory", "relevant_facts"):
        p["context"][key] = str(next_context[key]).strip()
    p["order"] += 1
    p["line_id"] = uuid4().hex
    p["brief"] = ""
    p["controls"] = {"interaction_mode": "automatico"}
    p["include_memory"] = {"permanent_memory": False, "physical_memory": False}
    p["required_channels"] = dict.fromkeys(CHANNELS, True)
    p["plan"] = p["review"] = p["next_context"] = None
    p["parts"] = dict.fromkeys(CHANNELS, "")
    p["versions"] = []


def dump_project(p):
    return json.dumps(p, ensure_ascii=False, indent=2)


def restore_project(raw):
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get("schema") != 1:
        raise ValueError("Arquivo de projeto incompatível.")
    required = new_project()
    for key in ("include_memory", "required_channels"):
        if key not in data:
            data[key] = required[key]
    if not required.keys() <= data.keys():
        raise ValueError("Projeto incompleto.")
    if not isinstance(data["context"], dict) or not CONTEXT_FIELDS.keys() <= data["context"].keys():
        raise ValueError("Subsídios inválidos.")
    if not isinstance(data["parts"], dict) or not set(CHANNELS) <= data["parts"].keys():
        raise ValueError("Segmentos inválidos.")
    if not isinstance(data["order"], int) or data["order"] < 1:
        raise ValueError("Ordem inválida.")
    if not all(isinstance(data[k], list) for k in ("history", "variants", "versions")):
        raise ValueError("Histórico inválido.")
    # Imported content never inherits a trusted model validation for the active draft.
    data["review"] = None
    data["next_context"] = None
    return data
