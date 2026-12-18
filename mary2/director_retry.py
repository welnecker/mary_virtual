"""Scoped requests for automatic authorial lines. No cross-turn cache."""
import json
import re
from dataclasses import dataclass, field


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def ordered_speech_fragments(quote, source):
    """Only explicit omissions, in one spoken turn. Never used for actions."""
    if not isinstance(quote, str) or not isinstance(source, str):
        return False
    chunks = re.split(r"\[\s*(?:…|\.{3})\s*\]|…|\.{3}", quote)
    if len(chunks) < 2:
        return False
    cursor = 0
    for chunk in chunks:
        chunk = chunk.strip()
        if not re.search(r"\w", chunk):
            return False
        # Do not match a partial word or reuse an earlier occurrence.
        pattern = (r"(?<!\w)" if re.match(r"\w", chunk) else "") + re.escape(chunk)
        if re.search(r"\w$", chunk):
            pattern += r"(?!\w)"
        match = re.compile(pattern).search(source, cursor)
        if not match:
            return False
        cursor = match.end()
    return True


@dataclass
class Review:
    stage: str
    limit: int
    prompt: str
    preserved: dict = field(default_factory=dict)
    repairs: dict = field(default_factory=dict)

    def merge(self, reply):
        if not self.repairs:
            return {**reply, **self.preserved}
        # Only replace requested slots. A missing/invalid repair cannot pass.
        result = dict(self.preserved)
        items = reply.get("itens")
        if not isinstance(items, list) or len(items) != len(self.repairs):
            raise ValueError("Reparo incompleto")
        for item, (key, (name, index, source)) in zip(items, self.repairs.items()):
            if not isinstance(item, dict) or item.get("id") != key or type(item.get("cumprida")) is not bool:
                raise ValueError("Parecer inválido para " + key)
            quote = item.get("evidencia")
            literal = isinstance(quote, str) and quote.strip() and quote in source
            if item["cumprida"] and not literal and not (
                name == "objetivos_guia" and ordered_speech_fragments(quote, source)
            ):
                raise ValueError("Evidência inválida para " + key)
            result[name] = list(result[name])
            result[name][index] = item
        return result


def evidence_review(issue, report, actions, expected, actual, action):
    if not report or not issue:
        return None
    errors = issue.split(". ")
    repairs, tasks = {}, []
    for error in errors:
        match = re.fullmatch(
            r"(?:Identificação ou evidência inválida|Parecer ausente ou inválido|Parecer inválido|Evidência inválida) para "
            r"((acao|fala)_([1-9]\d*))(?:: copie literalmente a fala pareada, sem paráfrase\.?)?", error)
        if not match:
            return None
        key, kind, number = match.groups()
        index = int(number) - 1
        physical = kind == "acao"
        name = "acoes_autorais" if physical else "objetivos_guia"
        items = report.get(name)
        count = len(actions if physical else expected)
        if not isinstance(items, list) or len(items) != count or index >= count or key in repairs:
            return None
        source = action if physical else actual[index]["text"]
        repairs[key] = (name, index, source)
        tasks.append(dict(id=key, requisito=actions[index] if physical else expected[index]["direction"],
                          anterior=items[index], fonte=source))
    prompt = (
        "Corrija apenas os pareceres indicados. Julgue cada requisito pela fonte correspondente. "
        "Ação exige execução pelo agente correto e citação contínua. Fala exige a intenção. Copie um trecho curto literal da fonte "
        "ou marque cumprida=false e explique em motivo. JSON na ordem "
        '{"itens":[{"id":"...","cumprida":true,"evidencia":"...","motivo":""}]}\n' + compact(tasks))
    return Review("DIRECTOR_EVIDENCE", min(2600, 100 + 150 * len(tasks)), prompt, report, repairs)


def channel_review(previous, parts, actions, expected, context):
    if not previous:
        return None
    before, result = previous
    changed = [key for key, value in parts.items() if value != before[key]]
    if len(changed) != 1 or result.get("technical_issue") or result.get("parse_error"):
        return None
    channel = changed[0]
    old = result.get("parsed_response") or {}
    if not old or set(result.get("failed_components", [])) - {channel}:
        return None
    keep = {}
    if channel != "speech":
        if not result.get("objectives_fulfilled") or not isinstance(old.get("objetivos_guia"), list):
            return None
        keep["objetivos_guia"] = old["objetivos_guia"]
    if channel != "action" and actions:
        checks = result.get("scene_completion", {}).get("authored_action_evaluations", [])
        if len(checks) != len(actions) or not all(c["fulfilled"] for c in checks):
            return None
        keep["acoes_autorais"] = old["acoes_autorais"]
    thought = old.get("pensamento_autoral")
    if channel != "thought" and isinstance(thought, dict) and thought.get("ok") is True:
        keep["pensamento_autoral"] = old["pensamento_autoral"]

    schema = {
        "cena_atual": {"cumprida": True, "evidencia": "", "faltou": ""},
        "coerencia_conversacional": {"ok": True}, "naturalidade": {"ok": True},
        "contradicao_dura": {"existe": False}, "violacao_revelacao": {"existe": False},
        "causalidade_temporal": {key: {"ok": True} for key in parts if parts[key]},
    }
    if "pensamento_autoral" not in keep and parts["thought"]:
        schema["pensamento_autoral"] = {"ok": True}
    if channel == "action" and actions:
        schema["acoes_autorais"] = [{"id": "acao_1", "cumprida": True, "evidencia": ""}]
    if channel == "speech":
        schema["objetivos_guia"] = [{"id": "fala_1", "cumprida": True, "evidencia": ""}]
    prompt = (
        f"Reavalie {channel} e suas relações com a cena. Confira continuidade, naturalidade, "
        "fatos, revelações, fidelidade emocional e antecipações na ordem ação, pensamento, falas. "
        "Não use falas futuras para justificar conhecimento anterior. Confira cada obrigação do canal "
        "na ordem, inclusive as já atendidas. Para acao_N exija execução pelo agente correto e citação "
        "literal só de action. Para fala_N valide intenção e cite apenas a fala na mesma posição. "
        "Se ausente, cumprida=false. Em falhas indique componentes (action, thought, speech), problema, "
        "correcao e trecho_mary literal (trecho na causalidade, trecho_pensamento no pensamento). "
        "Responda só JSON conforme o modelo, repetindo itens por ID. Avalie os booleanos independentemente.\n"
        + compact(schema) + "\n" + compact(context) + "\nResposta atual: " + compact(parts))
    size = {"action": max(700, 400 + 100 * len(actions)),
            "thought": 400, "speech": max(900, 400 + 100 * len(expected))}[channel]
    return Review("DIRECTOR_" + channel.upper(), min(2600, size), prompt, keep)
