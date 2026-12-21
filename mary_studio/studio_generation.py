"""Adapters for the existing Mary Core writer, parser, client and director."""
from __future__ import annotations

import json
import re

from direct_script import (build_isolated_scene_messages, build_direct_writer_prompt,
                           authored_dialogue_speakers, normalize_dialogue_name)
from direct_semantic_director import validate_direct_semantic_turn
from openrouter_client import chat
from output_filter import parse_isolated_scene, isolated_scene_issue, direct_output_issue, render_mary_segments
from studio_core import CHANNELS, input_digest, candidate_digest, check_plan, named_guide, effective_context, required_channels, validate_parts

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


_SPEECH_MARKER = re.compile(r"(?:\*\*)?\[(FALA|AÇÃO|ACAO|PENSAMENTO|INTENÇÃO|INTENCAO)\](?:\*\*)?[ \t]*:?", re.I)


def extract_verbal(raw, speech_guide):
    """Keep only explicit verbal blocks; without markers, accept nominal dialogue only."""
    text = str(raw or "").strip()
    text = re.sub(r"^\s*```(?:text|markdown)?\s*|\s*```\s*$", "", text, flags=re.I)
    markers = list(_SPEECH_MARKER.finditer(text))
    if markers:
        chunks = [text[m.end():markers[i+1].start() if i+1 < len(markers) else len(text)]
                  for i, m in enumerate(markers) if m.group(1).casefold() == "fala"]
        text = "\n".join(chunks).strip()
    if not text:
        raise ValueError("Nenhuma fala recuperável no retorno do Redator.")
    lines = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        # Common harmless model formatting, only at the speaker label.
        line = re.sub(r"^[-–—]\s+", "", line)
        line = re.sub(r"^\*\*([^:*\n]+):\*\*\s*", r"\1: ", line)
        line = re.sub(r"^\*\*([^:*\n]+)\*\*:\s*", r"\1: ", line)
        lines.append(line)
    speech = "\n".join(lines)
    if direct_output_issue(speech):
        raise ValueError("Retorno verbal contém instruções internas.")
    encoded = named_guide(speech)
    expected = [normalize_dialogue_name(n) for n in authored_dialogue_speakers(speech_guide)]
    actual = [normalize_dialogue_name(n) for n in authored_dialogue_speakers(encoded)]
    if not expected or actual != expected:
        raise ValueError("As participações verbais não correspondem à sequência autoral.")
    return speech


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
        enabled = required_channels(p)
        if not any(enabled.values()):
            raise ValueError("Ative pelo menos um segmento.")
        body = {"intencao_autoral": p["brief"], "subsídios": effective_context(p),
                "controles": p["controls"], "segmentos_obrigatorios": enabled}
        keys = ("action_guide", "thought_guide", "speech_guide")
        contract = (
            "Você planeja a produção de uma narrativa humana e fluida, não escreve a interação final. "
            "Retorne somente JSON com action_guide, thought_guide, speech_guide (strings). "
            "Por padrão, os três segmentos são obrigatórios, mesmo que a intenção do autor só descreva ação. "
            "Para cada segmento marcado true, elabore um guia significativo, nunca vazio, nunca 'Sem pensamento' "
            "ou equivalente. A ausência de instruções sobre pensamento ou diálogos NÃO significa ausência "
            "desses segmentos. Se o autor não especificar falas, planeje falas naturais dos personagens presentes, "
            "coerentes com a situação, o objetivo e o estilo, sem criar novos acontecimentos ou revelações. "
            "Se não especificar pensamento, planeje uma reflexão em primeira pessoa do personagem focal, "
            "conforme seus sentimentos e conhecimentos anteriores à fala. "
            "A descrição é concisa, concreta, sem ornamentação, microgestos ou elementos não autorizados. "
            "Para speech_guide, liste cada movimento verbal em ordem, com uma linha 'Interpretar Nome: intenção'. "
            "Para segmentos marcados false, retorne string vazia; para thought_guide desativado, 'Sem pensamento'. "
            "Não antecipe informações nem acontecimentos futuros. Contexto é subsídio, não nova missão."
        )
        messages = [{"role": "system", "content": contract},
                    {"role": "user", "content": json.dumps(body, ensure_ascii=False)}]
        for attempt in range(2):
            try:
                guides = _json(self.call(messages, "STUDIO_PLAN", temperature=0.3), keys)
                invalid = []
                for channel, key in zip(CHANNELS, keys):
                    if not enabled[channel]:
                        guides[key] = "Sem pensamento" if channel == "thought" else ""
                        continue
                    value = guides[key]
                    if not value or value.casefold().rstrip(".") in {
                        "sem pensamento", "sem descrição", "sem ação", "sem fala", "sem falas", "nenhum", "nenhuma"
                    }:
                        invalid.append(key)
                if invalid:
                    raise ValueError("Guias obrigatórios ausentes: " + ", ".join(invalid))
                if enabled["speech"] and any(not re.match(r"^Interpretar\s+[^:\n]+:\s*\S", x.strip(), re.I)
                                           for x in guides["speech_guide"].splitlines() if x.strip()):
                    raise ValueError("Plano verbal sem movimentos nominais válidos.")
                return {**guides, "input_digest": input_digest(p)}
            except ValueError as exc:
                if attempt:
                    raise ValueError("Planejamento incompleto. " + str(exc)) from exc
                messages.append({"role": "user", "content": "Corrija o plano anterior: " + str(exc) +
                                 ". Complete todos os segmentos marcados true; retorne o JSON completo."})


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
        enabled = required_channels(p)
        disabled = not enabled["thought"]
        active = tuple(k for k in targets if enabled[k])
        if not active:
            return {k: "" for k in targets}
        messages.append({"role": "system", "content": "Produza conteúdo final para os canais obrigatórios: "
                         + ", ".join(active) + ". Não omita um canal solicitado; não gere canais desativados."
                         + (" [AÇÃO] pode ficar vazio nesta interação." if not enabled["action"] else "")})
        raw = self.call(messages, "REDACTOR_SCENE", 900)
        parts = parse_isolated_scene(raw, thought_disabled=disabled)
        issue = isolated_scene_issue(parts, action_required="action" in active)
        if issue:
            raise ValueError(issue)
        if "thought" in active and not parts["thought"]:
            raise ValueError("Pensamento solicitado mas ausente.")
        return {k: parts[k] if enabled[k] else "" for k in targets}

    def speech(self, p, feedback=""):
        row = self.row(p)
        if not required_channels(p)["speech"]:
            return ""
        if not row["speech_guide"]:
            raise ValueError("Plano obrigatório de falas ausente. Gere novamente a interação.")
        prompt = build_direct_writer_prompt(row=row, user_text="", speech_only=True)
        scene = render_mary_segments((k, p["parts"][k]) for k in ("action", "thought"))
        # The shared runtime prompt has a legacy instruction to alternate channels.
        # Remove it for the editorial verbal-only pass; the other channels are frozen.
        prompt = prompt.replace(
            "Não misture os canais. Repita [FALA] ou [AÇÃO] sempre que alternar entre eles; "
            "não escreva fala de personagem dentro de [AÇÃO].",
            "Emita somente [FALA]. Não alterne canais."
        ).replace("Dentro de uma mesma participação, use quantos parágrafos forem naturais, sem repetir o nome.",
                  "Escreva cada participação em uma única linha, com o nome do personagem.")
        msgs = [{"role": "system", "content": prompt +
                 "\nQUALIDADE VERBAL: português brasileiro vivo e espontâneo, sem discurso explicativo, "
                 "frases feitas ou perguntas em série. Respeite o estilo e a identidade dos personagens. "
                 "O único canal autorizado nesta etapa é [FALA]."},
                {"role": "user", "content": "Cena e pensamento imutáveis (pensamento privado):\n" + scene +
                 "\nGere somente [FALA]. Cada participação em linha separada, Nome: texto. " +
                 "Não narre ações, não mude o plano verbal. Orientação editorial: " + feedback}]
        for attempt in range(2):
            raw = self.call(msgs, temperature=self.temperature if not attempt else 0.3)
            try:
                return extract_verbal(raw, row["speech_guide"])
            except ValueError as exc:
                if attempt:
                    raise ValueError("Não foi possível recuperar as falas após duas tentativas. " +
                                     str(exc)) from exc
                msgs.append({"role": "user", "content": "Corrija somente a saída verbal. " + str(exc) +
                             " Retorne [FALA], com uma linha por movimento nominal e na ordem prevista. "
                             "Não inclua descrição, pensamento ou explicações."})

    def review(self, p):
        row = self.row(p)
        parts = p["parts"]
        validate_parts(p)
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
