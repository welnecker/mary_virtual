"""Regression for authorial movements; no network or LLM calls."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
from direct_script import authored_dialogue_moves
from direct_semantic_director import _spoken_moves, _check_positional_moves, _objective_contract_example
import json

GUIDE = """Interpretar Coroa: Tudo bem.
Interpretar Mary: interprete alívio com a fala do coroa
Interpretar Mary: Que fotos lindas.
Interpretar Silvia: Pare de bisbilhotar.
Interpretar Mary: interprete a resposta para Silvia
Interpretar Coroa: Gostei da curiosidade."""
GOOD = """Coroa: Tudo bem.
Mary: Ufa, ainda bem!
Mary: Que fotos lindas.
Silvia: Pare de bisbilhotar.
Mary: Só estou elogiando.
Coroa: Gostei da curiosidade."""

def reports(actual):
    return [{"id": f"fala_{i+1}", "cumprida": True, "evidencia": item["text"]}
            for i, item in enumerate(actual)]

def test_independent_moves():
    guide, actual = authored_dialogue_moves(GUIDE), _spoken_moves(GOOD)
    assert len(guide) == len(actual) == 6
    assert guide[1]["direction"] == "interprete alívio com a fala do coroa"
    assert guide[1]["speaker"] == guide[2]["speaker"] == "Mary"
    normalized, technical = _check_positional_moves(guide, actual, reports(actual))
    assert not technical and all(item["found"] for item in normalized)

def test_evidence_cannot_be_reused_from_another_position():
    guide, actual = authored_dialogue_moves(GUIDE), _spoken_moves(GOOD)
    result = reports(actual)
    result[1]["evidencia"] = actual[2]["text"]
    result[4]["evidencia"] = actual[1]["text"]
    normalized, technical = _check_positional_moves(guide, actual, result)
    assert len(technical) == 2
    assert not normalized[1]["found"] and not normalized[4]["found"]

def test_missing_or_wrong_id_is_technical():
    guide, actual = authored_dialogue_moves(GUIDE), _spoken_moves(GOOD)
    result = reports(actual)
    assert _check_positional_moves(guide, actual, result[:-1])[1]
    result[1]["id"] = "fala_3"
    assert _check_positional_moves(guide, actual, result)[1]

def test_multiline_and_same_speaker():
    actual = _spoken_moves("[FALA] Mary: Ufa!\nAinda bem.\nMary: Que fotos lindas.\n[PENSAMENTO] não é fala")
    assert len(actual) == 2
    assert actual[0]["text"] == "Mary: Ufa!\nAinda bem."


def test_positional_contract_uses_exact_ids_and_boolean_field():
    guide = authored_dialogue_moves(GUIDE)
    example = json.loads("{" + _objective_contract_example(True, guide).rstrip(",") + "}")
    items = example["objetivos_guia"]
    assert [item["id"] for item in items] == [move["id"] for move in guide]
    assert all(set(item) == {"id", "cumprida", "motivo", "evidencia"} for item in items)
    assert all(isinstance(item["cumprida"], bool) for item in items)
    actual = _spoken_moves(GOOD)
    for item, spoken in zip(items, actual):
        item["evidencia"] = spoken["text"]
    normalized, technical = _check_positional_moves(guide, actual, items)
    assert not technical and all(item["found"] for item in normalized)


def test_legacy_contract_is_unchanged_and_not_mixed_with_positional():
    example = json.loads("{" + _objective_contract_example(False, []).rstrip(",") + "}")
    assert example == {"objetivos_guia": [
        {"objetivo": "", "alcancado": True, "fonte": "USUÁRIO", "evidencia": ""}
    ]}
    guide = authored_dialogue_moves(GUIDE)
    actual = _spoken_moves(GOOD)
    _, technical = _check_positional_moves(guide, actual, example["objetivos_guia"] * len(guide))
    assert len(technical) == len(guide)


from direct_semantic_director import trim_authorial_speech_tail, previous_published_segment

def test_only_unambiguous_trailing_moves_are_trimmed():
    row = {"_authorial_choices": True, "interaction_mode": "automatico", "speech_guide": GUIDE}
    extra = GOOD + "\nMary: Desfiles de moda! Que chique."
    assert trim_authorial_speech_tail(row, extra) == GOOD
    assert trim_authorial_speech_tail(row, GOOD) == GOOD
    missing = GOOD.replace("Mary: Ufa, ainda bem!\n", "")
    assert trim_authorial_speech_tail(row, missing) == missing
    inserted = GOOD.replace("Silvia: Pare", "Coroa: Outra fala.\nSilvia: Pare")
    assert trim_authorial_speech_tail(row, inserted) == inserted
    assert trim_authorial_speech_tail({**row, "_authorial_choices": False}, extra) == extra

def test_trim_preserves_original_multiline_and_markdown():
    row = {"_authorial_choices": True, "interaction_mode": "automatico",
           "speech_guide": "Interpretar Mary: Cumprimente.\nInterpretar Coroa: Responda."}
    text = "**Mary:** Olá!\nTudo bem?\n**Coroa:** Tudo ótimo."
    assert trim_authorial_speech_tail(row, text + "\nMary: Outra pergunta.") == text

def test_last_published_segment_is_scoped_to_chapter():
    records = [
        {"chapter_instance_id": "a", "mary_text": "Mary: antiga"},
        {"chapter_instance_id": "b", "mary_text": "Mary: última", "mary_action": "Mary acena."},
        {"chapter_instance_id": "b", "mary_text": ""},
        {"chapter_instance_id": "c", "mary_text": "Mary: outro capítulo"},
    ]
    assert previous_published_segment(records, "b") == "Ação: Mary acena.\nFalas:\nMary: última"
    assert previous_published_segment(records, "missing") == ""
    assert previous_published_segment(records, "") == ""


from direct_semantic_director import _temporal_contract_example, _check_temporal_report

def test_temporal_anticipation_rejects_both_channels_even_with_correct_names():
    thought = "Fotógrafo de desfiles de moda... isso é ouro."
    speech = "Mary: Ah, então eu tinha razão! Fotógrafo de moda.\nCoroa: Sou fotógrafo de desfiles de moda."
    report = {
        "thought": {"ok": False, "problema": "Profissão revelada só na fala_2.", "trecho": thought},
        "speech": {"ok": False, "problema": "Mary sabe a profissão antes da fala_2.", "trecho": "Fotógrafo de moda."},
    }
    normalized, technical = _check_temporal_report(True, report, thought, speech)
    assert not technical
    assert {channel for channel, item in normalized.items() if not item["ok"]} == {"thought", "speech"}

def test_temporal_report_allows_suspicion_and_known_context():
    thought = "Será que ele é fotógrafo?"
    speech = "Mary: Você trabalha com fotografia?\nCoroa: Sim."
    report = json.loads("{" + _temporal_contract_example(True).rstrip(",") + "}")["causalidade_temporal"]
    normalized, technical = _check_temporal_report(True, report, thought, speech)
    assert not technical and all(item["ok"] for item in normalized.values())

def test_temporal_contract_requires_report_and_literal_channel_evidence():
    report = {"thought": {"ok": False, "problema": "Antecipação", "trecho": "trecho ausente"},
              "speech": {"ok": True}}
    _, technical = _check_temporal_report(True, report, "Pensamento real.", "Mary: Olá.")
    assert technical
    _, technical = _check_temporal_report(True, {}, "Pensamento real.", "Mary: Olá.")
    assert len(technical) == 2
    assert _check_temporal_report(False, {}, "Pensamento real.", "Mary: Olá.") == ({}, [])
    assert _temporal_contract_example(False) == ""


def test_colloquial_evidence_normalization_preserves_original_speech():
    guide = authored_dialogue_moves("Interpretar Silvia: Responda à amiga.")
    actual = _spoken_moves("Silvia: Eu nem quero saber... mas digo uma coisa... não é pra qualquer um não, viu?")
    report = [{"id": "fala_1", "cumprida": True,
               "evidencia": "Eu nem quero saber... mas digo uma coisa... não é para qualquer um não, viu?"}]
    normalized, technical = _check_positional_moves(guide, actual, report)
    assert not technical and normalized[0]["found"]
    assert normalized[0]["evidence"] == actual[0]["text"]
    assert "pra" in normalized[0]["evidence"]


def test_evidence_mismatch_is_technical_not_narrative():
    guide = authored_dialogue_moves("Interpretar Silvia: Responda à amiga.")
    actual = _spoken_moves("Silvia: Não é pra qualquer um.")
    report = [{"id": "fala_1", "cumprida": True, "evidencia": "É para todo mundo."}]
    normalized, technical = _check_positional_moves(guide, actual, report)
    assert technical and not normalized[0]["found"]
    report[0]["cumprida"] = False
    report[0]["evidencia"] = ""
    normalized, technical = _check_positional_moves(guide, actual, report)
    assert not technical and not normalized[0]["found"]


def test_colloquial_normalization_does_not_change_other_words():
    from direct_semantic_director import _normalize_positional_evidence
    assert _normalize_positional_evidence("pra") == _normalize_positional_evidence("para")
    assert _normalize_positional_evidence("prato") == "prato"
    assert _normalize_positional_evidence("parada") == "parada"
    assert _normalize_positional_evidence("não pra mim") != _normalize_positional_evidence("para mim")
