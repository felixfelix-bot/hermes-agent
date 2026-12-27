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
