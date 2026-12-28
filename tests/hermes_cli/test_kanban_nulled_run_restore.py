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


def test_restore_helper_requires_an_expected_run(conn):
    task_id, _run_id = _claimed_then_detached(conn)

    assert kb._restore_expected_open_run(conn, task_id, None) is False
    assert kb.get_task(conn, task_id).current_run_id is None


def test_restore_helper_rejects_a_run_owned_by_another_task(conn):
    task_id, _run_id = _claimed_then_detached(conn)
    other_id = kb.create_task(conn, title="other worker", assignee="worker")
    other = kb.claim_task(conn, other_id)
    assert other and other.current_run_id is not None

    assert kb._restore_expected_open_run(conn, task_id, other.current_run_id) is False
    assert kb.get_task(conn, task_id).current_run_id is None


def test_restore_helper_rejects_a_missing_run(conn):
    task_id, run_id = _claimed_then_detached(conn)

    assert kb._restore_expected_open_run(conn, task_id, run_id + 1000) is False
    assert kb.get_task(conn, task_id).current_run_id is None


def test_restore_helper_never_overwrites_a_replacement_pointer(conn):
    task_id, run_id = _claimed_then_detached(conn)
    other_id = kb.create_task(conn, title="replacement run", assignee="worker")
    other = kb.claim_task(conn, other_id)
    assert other and other.current_run_id is not None
    conn.execute(
        "UPDATE tasks SET current_run_id = ? WHERE id = ?",
        (other.current_run_id, task_id),
    )
    conn.commit()

    assert kb._restore_expected_open_run(conn, task_id, run_id) is False
    assert kb.get_task(conn, task_id).current_run_id == other.current_run_id


def test_restore_helper_requires_the_task_to_remain_running(conn):
    task_id, run_id = _claimed_then_detached(conn)
    conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (task_id,))
    conn.commit()

    assert kb._restore_expected_open_run(conn, task_id, run_id) is False
    task = kb.get_task(conn, task_id)
    assert task.status == "ready"
    assert task.current_run_id is None

def _claimed_review_task(conn):
    task_id = kb.create_task(conn, title="review hold", assignee="builder")
    implementation = kb.claim_task(conn, task_id, claimer="builder:1")
    assert implementation and implementation.current_run_id is not None
    assert kb.request_review(
        conn, task_id, summary="ready for review", reviewer="reviewer",
        expected_run_id=implementation.current_run_id,
    )
    review = kb.claim_review_task(conn, task_id, claimer="reviewer:1")
    assert review and review.current_run_id is not None
    return task_id, implementation.current_run_id, review.current_run_id


@pytest.mark.parametrize("transition", ["complete", "block", "review"])
def test_terminal_run_cannot_restore_detached_pointer_for_any_transition(conn, transition):
    task_id, run_id = _claimed_then_detached(conn)
    conn.execute(
        "UPDATE task_runs SET status = 'blocked', outcome = 'blocked', ended_at = 1 WHERE id = ?",
        (run_id,),
    )
    conn.commit()

    if transition == "complete":
        ok = kb.complete_task(conn, task_id, result="done", expected_run_id=run_id)
    elif transition == "block":
        ok = kb.block_task(
            conn, task_id, reason="needs input", kind="needs_input", expected_run_id=run_id,
        )
    else:
        ok = kb.request_review(
            conn, task_id, summary="ready", reviewer="reviewer", expected_run_id=run_id,
        )

    assert ok is False
    task = kb.get_task(conn, task_id)
    assert task.status == "running"
    assert task.current_run_id is None


def test_force_complete_allows_detached_pointer_without_expected_run(conn):
    task_id, _run_id = _claimed_then_detached(conn)

    assert kb.complete_task(conn, task_id, result="done", force=True) is True
    assert kb.get_task(conn, task_id).status == "done"


def test_request_changes_restores_detached_reviewer_run(conn):
    task_id, _implementation_run, review_run = _claimed_review_task(conn)
    conn.execute("UPDATE tasks SET current_run_id = NULL WHERE id = ?", (task_id,))
    conn.commit()

    ok, detail = kb.request_changes(
        conn, task_id, reason="please revise", expected_run_id=review_run,
    )

    assert (ok, detail) == (True, "builder")
    task = kb.get_task(conn, task_id)
    assert task.status == "ready"
    assert task.assignee == "builder"
    assert task.current_run_id is None
    run = conn.execute(
        "SELECT ended_at, outcome FROM task_runs WHERE id = ?", (review_run,),
    ).fetchone()
    assert run["ended_at"] is not None
    assert run["outcome"] == "changes_requested"


def test_request_changes_detached_requires_expected_open_run(conn):
    task_id, _implementation_run, review_run = _claimed_review_task(conn)
    conn.execute("UPDATE tasks SET current_run_id = NULL WHERE id = ?", (task_id,))
    conn.execute(
        "UPDATE task_runs SET status = 'done', outcome = 'completed', ended_at = 1 WHERE id = ?",
        (review_run,),
    )
    conn.commit()

    ok, detail = kb.request_changes(
        conn, task_id, reason="please revise", expected_run_id=review_run,
    )

    assert ok is False
    assert "active review run" in (detail or "")
    task = kb.get_task(conn, task_id)
    assert task.status == "running"
    assert task.current_run_id is None


def test_request_changes_late_refusal_does_not_persist_restore(conn):
    task_id, _implementation_run, review_run = _claimed_review_task(conn)
    conn.execute(
        "DELETE FROM task_events WHERE task_id = ? AND kind = 'review_requested'",
        (task_id,),
    )
    conn.execute("UPDATE tasks SET current_run_id = NULL WHERE id = ?", (task_id,))
    conn.commit()

    ok, detail = kb.request_changes(
        conn, task_id, reason="please revise", expected_run_id=review_run,
    )

    assert ok is False
    assert "no prior review_requested" in (detail or "")
    assert kb.get_task(conn, task_id).current_run_id is None


def test_request_review_detached_resolves_implementer_from_expected_run(conn):
    task_id, run_id = _claimed_then_detached(conn)
    # Force the fallback to be unusable: assignee equals the reviewer name.
    conn.execute("UPDATE tasks SET assignee = 'reviewer' WHERE id = ?", (task_id,))
    conn.commit()

    assert kb.request_review(
        conn, task_id, summary="ready", reviewer="reviewer", expected_run_id=run_id,
    ) is True

    event = [
        e for e in kb.list_events(conn, task_id) if e.kind == "review_requested"
    ][-1]
    assert event.payload["implementer"] == "worker"

def test_completion_contract_card_repairs_detached_pointer(conn, monkeypatch):
    from hermes_cli import kanban_pr_acceptance_store as store

    monkeypatch.setattr(
        store, "collect_acceptance",
        lambda contract, published_pr: {"ok": True, "classification": "success", "checks": []},
    )
    task_id = kb.create_task(
        conn, title="contracted worker", assignee="worker",
        completion_contract="example/hermes-agent",
    )
    claimed = kb.claim_task(conn, task_id, claimer="worker:1")
    assert claimed and claimed.current_run_id is not None
    run_id = claimed.current_run_id
    conn.execute("UPDATE tasks SET current_run_id = NULL WHERE id = ?", (task_id,))
    conn.commit()

    assert kb.complete_task(conn, task_id, result="done", expected_run_id=run_id) is True
    task = kb.get_task(conn, task_id)
    assert task.status == "done"
    run = conn.execute(
        "SELECT ended_at, outcome FROM task_runs WHERE id = ?", (run_id,),
    ).fetchone()
    assert run["ended_at"] is not None
    assert run["outcome"] == "completed"


def test_completion_contract_card_rejects_terminal_expected_run(conn, monkeypatch):
    from hermes_cli import kanban_pr_acceptance_store as store

    monkeypatch.setattr(
        store, "collect_acceptance",
        lambda contract, published_pr: {"ok": True, "classification": "success", "checks": []},
    )
    task_id = kb.create_task(
        conn, title="contracted terminal", assignee="worker",
        completion_contract="example/hermes-agent",
    )
    claimed = kb.claim_task(conn, task_id, claimer="worker:1")
    assert claimed and claimed.current_run_id is not None
    run_id = claimed.current_run_id
    conn.execute("UPDATE tasks SET current_run_id = NULL WHERE id = ?", (task_id,))
    conn.execute(
        "UPDATE task_runs SET status = 'done', outcome = 'completed', ended_at = 1 WHERE id = ?",
        (run_id,),
    )
    conn.commit()

    assert kb.complete_task(conn, task_id, result="done", expected_run_id=run_id) is False
    task = kb.get_task(conn, task_id)
    assert task.status == "running"
    assert task.current_run_id is None
