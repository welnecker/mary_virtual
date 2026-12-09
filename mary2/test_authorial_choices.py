"""Regression tests for terminal authorial conflict branches (no LLM calls)."""
import sys
from pathlib import Path
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from direct_script import (advance_emitted_automatic_line, conflict_button_labels,
                           current_direct_row, ensure_direct_state, mark_direct_line_emitted)


def rows():
    return [
        {"order": 11, "conflict_choice": "conflito: Aceitar desculpas | Recusar desculpas",
         "_authorial_choices": True, "interaction_mode": "automatico"},
        {"order": 12, "_conflict_row": True, "_authorial_choices": True, "interaction_mode": "automatico"},
        {"order": 13, "_conflict_row": True, "_authorial_choices": True, "interaction_mode": "automatico"},
        {"order": 14, "_authorial_choices": True, "interaction_mode": "automatico"},
    ]


def start():
    script = rows()
    narrative = {}
    state = ensure_direct_state(narrative, script)
    mark_direct_line_emitted(state, script[0], script)
    return script, narrative, state


def test_accept_skips_conflicts_and_preserves_decision_context():
    script, narrative, state = start()
    assert advance_emitted_automatic_line(state, script, choice="main",
                                          expected_labels=conflict_button_labels(script[0]))
    assert state["current_order"] == 14
    assert state["completed_orders"] == [11]
    assert "Aceitar desculpas" in current_direct_row(script, state)["initial_description"]


def test_reject_executes_only_conflicts_and_finishes_after_reload():
    script, narrative, state = start()
    assert advance_emitted_automatic_line(state, script, choice="conflict",
                                          expected_labels=conflict_button_labels(script[0]))
    for order in (12, 13):
        row = current_direct_row(script, ensure_direct_state(narrative, script))
        assert row["order"] == order
        mark_direct_line_emitted(state, row, script)
        assert advance_emitted_automatic_line(state, script)
    assert state["conflict_ended"] and state["completed"]
    assert state["completed_orders"] == [11, 12, 13]
    assert current_direct_row(script, ensure_direct_state(narrative, script)) == {}


def test_requires_explicit_choice_and_rejects_changed_labels():
    script, narrative, state = start()
    with pytest.raises(ValueError):
        advance_emitted_automatic_line(state, script)
    with pytest.raises(ValueError):
        advance_emitted_automatic_line(state, script, choice="main",
                                      expected_labels=("Old", "New"))
    assert state["automatic_emitted_order"] == 11


def test_plain_marker_and_invalid_format():
    assert conflict_button_labels({"conflict_choice": "conflito"}) == ("Aceitar", "Recusar")
    with pytest.raises(ValueError):
        conflict_button_labels({"conflict_choice": "conflito: Aceitar"})
