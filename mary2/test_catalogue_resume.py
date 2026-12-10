import json
from persistence import _active_run_candidates

def _row(run, player, chapter, status="active"):
    return dict(run_id=run, player_id=player, status=status,
                story_state_json=json.dumps({"narrative": {"chapter_id": chapter}}))

def test_catalogue_excludes_archived_and_other_players():
    rows = [_row("old", "u", "sheet:A", "archived"),
            _row("new", "u", "sheet:A"),
            _row("other", "u", "sheet:B"),
            _row("foreign", "v", "sheet:A")]
    assert [r["run_id"] for r in _active_run_candidates(rows, "u", "sheet:A")] == ["new"]
    assert [r["run_id"] for r in _active_run_candidates(rows, "u", "sheet:B")] == ["other"]
    assert not _active_run_candidates(rows, "u", run_id="old")
