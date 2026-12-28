"""Worker task IDs may be own-board-qualified but never cross board scope."""
from __future__ import annotations

import json
from pathlib import Path

import pytest


@pytest.fixture
def worker(monkeypatch, tmp_path):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_PROFILE", "worker")
    monkeypatch.setenv("HERMES_KANBAN_BOARD", "default")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    with kbc.connect() as conn:
        task_id = kb.create_task(conn, title="scoped", assignee="worker")
        claimed = kb.claim_task(conn, task_id)
        assert claimed and claimed.current_run_id
    monkeypatch.setenv("HERMES_KANBAN_TASK", task_id)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(claimed.current_run_id))
    return task_id


def test_normalization_accepts_only_own_board_qualifier(worker, monkeypatch):
    from tools import kanban_tools as kt
    assert kt._normalize_task_id(worker) == worker
    assert kt._normalize_task_id(f"default:{worker}") == worker
    assert kt._normalize_task_id(f"other:{worker}") == f"other:{worker}"
    monkeypatch.delenv("HERMES_KANBAN_BOARD")
    assert kt._normalize_task_id(f"default:{worker}") == f"default:{worker}"


def test_qualified_worker_can_complete_own_card_but_foreign_is_refused(worker, monkeypatch):
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from tools import kanban_tools as kt
    monkeypatch.setenv("HERMES_KANBAN_TASK", f"default:{worker}")

    denied = json.loads(kt._handle_complete({"task_id": f"other:{worker}", "summary": "no"}))
    assert denied.get("ok") is not True
    with kbc.connect() as conn:
        assert kb.get_task(conn, worker).status == "running"

    done = json.loads(kt._handle_complete({"task_id": f"default:{worker}", "summary": "yes"}))
    assert done["ok"] is True
    with kbc.connect() as conn:
        assert kb.get_task(conn, worker).status == "done"


def test_qualified_env_without_board_pin_fails_closed(worker, monkeypatch):
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from tools import kanban_tools as kt
    monkeypatch.delenv("HERMES_KANBAN_BOARD")
    monkeypatch.setenv("HERMES_KANBAN_TASK", f"default:{worker}")
    result = json.loads(kt._handle_complete({"summary": "must fail"}))
    assert result.get("ok") is not True
    with kbc.connect() as conn:
        assert kb.get_task(conn, worker).status == "running"


@pytest.mark.parametrize("value, expected", [
    (None, None),
    ("", None),
    ("  \t", None),
    ("default:", "default:"),
    ("default: t_123", "default: t_123"),
    ("default:t_123:extra", "default:t_123:extra"),
    ("default:not-a-task", "default:not-a-task"),
    ("Bad Board:t_123", "Bad Board:t_123"),
    (":t_123", ":t_123"),
])
def test_normalization_leaves_empty_and_malformed_values_safe(
    worker, value, expected,
):
    from tools import kanban_tools as kt

    assert kt._normalize_task_id(value) == expected


@pytest.mark.parametrize("operation", ["block", "review"])
def test_qualified_worker_id_supports_block_and_review(worker, monkeypatch, operation):
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from tools import kanban_tools as kt

    monkeypatch.setenv("HERMES_KANBAN_TASK", f"default:{worker}")
    if operation == "block":
        # Omit task_id to exercise the dispatcher-owned implicit worker scope.
        result = json.loads(kt._handle_block({
            "reason": "waiting for external input",
            "kind": "needs_input",
        }))
        expected_status = "blocked"
    else:
        result = json.loads(kt._handle_request_review({
            "task_id": f"default:{worker}",
            "summary": "implementation and verification are ready",
        }))
        expected_status = "review"

    assert result["ok"] is True
    assert result["task_id"] == worker
    with kbc.connect() as conn:
        assert kb.get_task(conn, worker).status == expected_status


def test_qualified_worker_auto_heartbeat_uses_normalized_scope(worker, monkeypatch):
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from tools import kanban_tools as kt

    monkeypatch.setenv("HERMES_KANBAN_TASK", f"default:{worker}")
    monkeypatch.setattr(kt, "_auto_heartbeat_last_attempt", 0.0)

    assert kt.heartbeat_current_worker_from_env() is True
    # A second activity tick in the same minute must not write again.
    assert kt.heartbeat_current_worker_from_env() is False
    with kbc.connect() as conn:
        task = kb.get_task(conn, worker)
        assert task.status == "running"
        assert task.current_run_id is not None


def test_qualified_worker_receives_new_operator_comments(worker, monkeypatch):
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from tools import kanban_tools as kt

    class Agent:
        def __init__(self):
            self.notes = []

        def steer(self, note):
            self.notes.append(note)
            return True

    monkeypatch.setenv("HERMES_KANBAN_TASK", f"default:{worker}")
    monkeypatch.setattr(kt, "_comment_poll_last_attempt", 0.0)
    monkeypatch.setattr(kt, "_comment_watermark", {})
    agent = Agent()
    with kbc.connect() as conn:
        kb.add_comment(conn, worker, author="operator", body="first note")

    # The first poll establishes the watermark without replaying old history.
    assert kt.inject_new_comments_from_env(agent) is False
    with kbc.connect() as conn:
        kb.add_comment(conn, worker, author="operator", body="new instruction")
    monkeypatch.setattr(kt, "_comment_poll_last_attempt", 0.0)

    assert kt.inject_new_comments_from_env(agent) is True
    assert len(agent.notes) == 1
    assert "new instruction" in agent.notes[0]
    assert "first note" not in agent.notes[0]


def test_delegate_activity_does_not_heartbeat_qualified_worker(worker, monkeypatch):
    from tools import kanban_tools as kt

    monkeypatch.setenv("HERMES_KANBAN_TASK", f"default:{worker}")
    monkeypatch.setattr(kt, "_auto_heartbeat_last_attempt", 0.0)
    monkeypatch.setattr(kt, "_is_delegated_child_context", lambda: True)

    assert kt.heartbeat_current_worker_from_env() is False
    assert kt._auto_heartbeat_last_attempt == 0.0


def test_qualified_worker_auto_heartbeat_reports_second_write_failure(
    worker, monkeypatch,
):
    from hermes_cli import kanban_db_dispatch as kbd
    from tools import kanban_tools as kt

    monkeypatch.setenv("HERMES_KANBAN_TASK", f"default:{worker}")
    monkeypatch.setattr(kt, "_auto_heartbeat_last_attempt", 0.0)

    def fail_worker_heartbeat(*args, **kwargs):
        raise RuntimeError("simulated heartbeat storage failure")

    monkeypatch.setattr(kbd, "heartbeat_worker", fail_worker_heartbeat)
    assert kt.heartbeat_current_worker_from_env() is False

def test_foreign_qualified_env_without_arg_fails_closed(worker, monkeypatch):
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from tools import kanban_tools as kt

    monkeypatch.setenv("HERMES_KANBAN_TASK", f"other:{worker}")
    result = json.loads(kt._handle_complete({"summary": "must fail"}))

    assert result.get("ok") is not True
    with kbc.connect() as conn:
        assert kb.get_task(conn, worker).status == "running"


def test_qualified_worker_create_preserves_bare_owner_provenance(worker, monkeypatch):
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from tools import kanban_tools as kt

    with kbc.connect() as conn:
        owner = kb.create_task(
            conn, title="owner", assignee="worker", session_id="durable-session",
        )
        claimed = kb.claim_task(conn, owner, claimer="worker:1")
        assert claimed and claimed.current_run_id

    monkeypatch.setenv("HERMES_KANBAN_TASK", f"default:{owner}")
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(claimed.current_run_id))
    result = json.loads(kt._handle_create({"title": "qualified child", "assignee": "worker"}))

    assert result["ok"] is True
    with kbc.connect() as conn:
        child = kb.get_task(conn, result["task_id"])
        created = [
            e for e in kb.list_events(conn, child.id) if e.kind == "created"
        ][-1]
        assert created.payload["creator_task_id"] == owner
        assert child.session_id == "durable-session"

def test_foreign_qualified_env_create_records_no_unresolvable_creator(worker, monkeypatch):
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from tools import kanban_tools as kt

    monkeypatch.setenv("HERMES_KANBAN_TASK", f"other:{worker}")
    result = json.loads(kt._handle_create({"title": "foreign child", "assignee": "worker"}))

    assert result["ok"] is True
    with kbc.connect() as conn:
        child = kb.get_task(conn, result["task_id"])
        created = [
            e for e in kb.list_events(conn, child.id) if e.kind == "created"
        ][-1]
        assert created.payload["creator_task_id"] is None
        assert child.session_id is None
