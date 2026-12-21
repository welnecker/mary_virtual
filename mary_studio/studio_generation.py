"""Adapters for the existing Mary Core writer, parser, client and director."""
from __future__ import annotations

import json
import re

from direct_script import build_isolated_scene_messages, build_direct_writer_prompt
from direct_semantic_director import validate_direct_semantic_turn
from openrouter_client import chat
from output_filter import parse_isolated_scene, isolated_scene_issue, parse_mary_components, render_mary_segments
from studio_core import CHANNELS, input_digest, candidate_digest, check_plan, named_guide, effective_context

HUMANIZER = """
HUMANIZAÇÃO — QUALIDADE EXPRESSIVA
Os três guias e o estilo da linha definem o conteúdo, as emoções e a intensidade;
este contrato aprimora apenas a expressão, sem mudar a autoria.
[AÇÃO]: linguagem concreta e proporcional ao acontecimento; evite microgestos,
clima e sensações de preenchimento. Preserve os movimentos relevantes da cena.
[FALA]: português brasileiro vivo, situado e espontâneo, sem discurso explicativo,
frases feitas ou perguntas em série quando a conversa pede espaço para resposta.
[PENSAMENTO]: voz interior própria, íntima e natural; expresse as emoções,
motivações e conflitos que emergirem da conversa e do PENSAMENTO-GUIA, sem
impor categorias emocionais fixas nem converter pensamento em ação obrigatória.
Se mostrado antes do diálogo, expresse apenas o que Mary sente ou sabe naquele
instante; não resuma antecipadamente as falas, reações e decisões da cena.
Evite que ação, fala e pensamento repitam a mesma informação por obrigação.
Não fixe comprimento nem intensidade: acompanhe o roteiro e a conversa real.
"""


def _json(raw, keys):
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", text, flags=re.I)
    value = json.loads(text)
    if not isinstance(value, dict) or any(not isinstance(value.get(k), str) for k in keys):
        raise ValueError("O modelo não devolveu o objeto textual esperado.")
    return {k: value[k].strip() for k in keys}


class Generator:
    def __init__(self, api_key, model, director_model=None, fallback=None, temperature=0.8,
                 request=chat, director=validate_direct_semantic_turn):
        self.api_key, self.model = api_key, model
        self.director_model, self.fallback = director_model or model, fallback
        self.temperature, self.request, self.director = temperature, request, director

    def call(self, messages, stage="REDACTOR", max_tokens=1800, model=None, temperature=None):
        return self.request(api_key=self.api_key, model=model or self.model,
                            fallback_model=self.fallback, messages=messages,
                            temperature=self.temperature if temperature is None else temperature,
                            max_tokens=max_tokens, call_type=stage)

    def plan(self, p):
        if not p["brief"].strip() or not p["script"].strip():
            raise ValueError("Informe roteiro e o que acontece.")
        body = {"intencao_autoral": p["brief"], "subsídios": effective_context(p), "controles": p["controls"]}
        keys = ("action_guide", "thought_guide", "speech_guide")
        contract = ("Organize a intenção do autor em guias internos, sem escrever a interação final. "
                    "Retorne somente JSON com action_guide, thought_guide, speech_guide (strings). "
                    "Descrição e pensamento recebem somente fatos disponíveis antes da fala, nunca seu conteúdo futuro. "
                    "Use 'Sem pensamento' se não houver pensamento. Para speech_guide, liste cada movimento verbal "
                    "na ordem autorizada, com uma linha 'Interpretar Nome: intenção'. Não invente movimentos, "
                    "personagens, acontecimentos ou conteúdo futuro. Se não houver fala, use string vazia. "
                    "Contexto é subsídio, não nova missão.")
        guides = _json(self.call([{"role": "system", "content": contract},
                                  {"role": "user", "content": json.dumps(body, ensure_ascii=False)}],
                                 "STUDIO_PLAN", temperature=0.3), keys)
        if guides["speech_guide"] and any(not re.match(r"^Interpretar\s+[^:\n]+:\s*\S", x.strip(), re.I)
                                         for x in guides["speech_guide"].splitlines() if x.strip()):
            raise ValueError("Plano verbal sem movimentos nominais válidos.")
        return {**guides, "input_digest": input_digest(p)}

    def row(self, p):
        check_plan(p)
        return {**effective_context(p), **p["controls"], **p["plan"], "order": p["order"],
                "script_name": p["script"], "_authorial_choices": True, "_line_memory": True,
                "interaction_mode": "automatico"}

    def scene(self, p, targets=("action", "thought"), feedback=""):
        row = self.row(p)
        messages = build_isolated_scene_messages(row=row)
        messages.append({"role": "system", "content": HUMANIZER})
        if feedback or len(targets) == 1:
            frozen = {k: p["parts"][k] for k in ("action", "thought") if k not in targets}
            messages.append({"role": "user", "content": json.dumps({
                "revisar_somente": list(targets), "canais_imutaveis": frozen,
                "versao_anterior": {k: p["parts"][k] for k in targets},
                "orientacao": feedback}, ensure_ascii=False)})
        disabled = row["thought_guide"].casefold() == "sem pensamento"
        if disabled and targets == ("thought",):
            return {"thought": ""}
        raw = self.call(messages, "REDACTOR_SCENE", 900)
        parts = parse_isolated_scene(raw, thought_disabled=disabled)
        issue = isolated_scene_issue(parts, action_required="action" in targets and bool(row["action_guide"]))
        if issue:
            raise ValueError(issue)
        if "thought" in targets and not disabled and row["thought_guide"] and not parts["thought"]:
            raise ValueError("Pensamento solicitado mas ausente.")
        return {k: parts[k] for k in targets}

    def speech(self, p, feedback=""):
        row = self.row(p)
        if not row["speech_guide"]:
            return ""
        prompt = build_direct_writer_prompt(row=row, user_text="", speech_only=True)
        scene = render_mary_segments((k, p["parts"][k]) for k in ("action", "thought"))
        msgs = [{"role": "system", "content": HUMANIZER + "\n" + prompt},
                {"role": "user", "content": "Cena e pensamento imutáveis (pensamento privado):\n" + scene +
                 "\nGere somente [FALA]. Cada participação em linha separada, Nome: texto. " +
                 "Não narre ações, não mude o plano verbal. Orientação editorial: " + feedback}]
        raw = self.call(msgs)
        if not re.match(r"^\s*\[FALA\]", raw, re.I) or re.search(r"\[(?:AÇÃO|ACAO|PENSAMENTO)\]", raw, re.I):
            raise ValueError("Redator verbal retornou canais indevidos.")
        speech = parse_mary_components(raw)["speech"]
        if not speech:
            raise ValueError("Fala solicitada mas ausente.")
        named_guide(speech)
        return speech

    def review(self, p):
        row = self.row(p)
        parts = p["parts"]
        named_guide(parts["speech"])
        result = self.director(api_key=self.api_key, model=self.director_model, fallback_model=self.fallback,
                              row=row, interpretation={}, mary_text=parts["speech"],
                              mary_thought=parts["thought"], mary_action=parts["action"])
        reasons = [str(result.get(k, "")) for k in ("technical_issue", "missing", "reason") if result.get(k)]
        # A second, independent editorial check compares the final text to the original brief, not only the derived plan.
        editorial = _json(self.call([
            {"role": "system", "content": "Avalie fidelidade à intenção original, cronologia, fluidez, vozes e contexto. "
             "Não adicione requisitos. Retorne JSON com status (APROVADO ou REPROVADO) e motivo (string)."},
            {"role": "user", "content": json.dumps({"intencao": p["brief"], "contexto": effective_context(p),
                "controles": p["controls"], "texto_final": parts}, ensure_ascii=False)}], "STUDIO_REVIEW",
                model=self.director_model, temperature=0.2), ("status", "motivo"))
        return {"digest": candidate_digest(p), "ok": result.get("fulfilled") is True
                and editorial["status"].upper() == "APROVADO", "reasons": reasons + [editorial["motivo"]]}

    def summarize(self, p):
        from studio_core import review_ok
        if not review_ok(p):
            raise ValueError("Valide antes de preparar o contexto.")
        keys = ("instant_memory", "relevant_facts")
        return _json(self.call([
            {"role": "system", "content": "Atualize apenas o estado local e fatos anteriores para a próxima linha. "
             "Preserve fatos, vestimentas, local, conhecimento individual e intenções; não antecipe acontecimentos, "
             "não transforme planos em ações. Retorne apenas JSON com instant_memory e relevant_facts, strings."},
            {"role": "user", "content": json.dumps({"contexto": effective_context(p), "interacao_aprovada": p["parts"]},
                                                   ensure_ascii=False)}],
            "STUDIO_CONTEXT", model=self.director_model, temperature=0.2), keys)
