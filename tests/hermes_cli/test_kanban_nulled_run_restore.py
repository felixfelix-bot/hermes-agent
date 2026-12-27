"""Regression: a worker may finish after an external hold nulled its run pointer."""
from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


@pytest.fixture
def conn(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    db_path = kb.kanban_db_path(board="default")
    kb._INITIALIZED_PATHS.discard(str(db_path.resolve()))
    kb.init_db()
    with kbc.connect() as connection:
        yield connection


def _claimed_then_detached(conn):
    task_id = kb.create_task(conn, title="external hold detached run", assignee="worker")
    claimed = kb.claim_task(conn, task_id)
    assert claimed and claimed.current_run_id is not None
    run_id = claimed.current_run_id
    conn.execute("UPDATE tasks SET current_run_id = NULL WHERE id = ?", (task_id,))
    conn.commit()
    return task_id, run_id


@pytest.mark.parametrize("transition", ["complete", "block", "review"])
def test_expected_open_run_is_restored_before_terminal_transition(conn, transition):
    """Only the worker's still-open expected run may repair a detached pointer."""
    task_id, run_id = _claimed_then_detached(conn)

    if transition == "complete":
        ok = kb.complete_task(conn, task_id, result="done", expected_run_id=run_id)
        expected_status, expected_outcome = "done", "completed"
    elif transition == "block":
        ok = kb.block_task(conn, task_id, reason="needs input", kind="needs_input", expected_run_id=run_id)
        expected_status, expected_outcome = "blocked", "blocked"
    else:
        ok = kb.request_review(conn, task_id, summary="ready", reviewer="reviewer", expected_run_id=run_id)
        expected_status, expected_outcome = "review", "review_requested"

    assert ok is True
    task = kb.get_task(conn, task_id)
    assert task.status == expected_status
    assert task.current_run_id is None
    run = conn.execute("SELECT ended_at, outcome FROM task_runs WHERE id = ?", (run_id,)).fetchone()
    assert run["ended_at"] is not None
    assert run["outcome"] == expected_outcome


def test_terminal_or_wrong_run_cannot_restore_detached_pointer(conn):
    task_id, run_id = _claimed_then_detached(conn)
    conn.execute("UPDATE task_runs SET status='blocked', outcome='blocked', ended_at=1 WHERE id = ?", (run_id,))
    conn.commit()

    assert kb.complete_task(conn, task_id, result="done", expected_run_id=run_id) is False
    assert kb.get_task(conn, task_id).status == "running"
    assert kb.get_task(conn, task_id).current_run_id is None
