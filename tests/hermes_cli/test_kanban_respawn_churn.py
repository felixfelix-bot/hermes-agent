"""D-128 §8.5 — dispatcher respawn churn protection (ported onto v0.21.5).

Covers the two churn layers re-sited onto upstream's dispatch guard:

  1. Exponential respawn backoff keyed on ``consecutive_failures`` /
     ``last_failure_at`` (guard reason ``"backoff"``).
  2. Windowed max-respawn cap counting ``spawned`` events over 24h
     (guard reason ``"respawn_churn"``).

Layer 3 (identical-failure quarantine) is NOT ported here: upstream already
sticky-blocks systemic same-error crashes (>= 3 identical fingerprints in one
detect tick) in ``_account_crashes``.

Run via scripts/run_tests.sh so the hermetic conftest applies.
"""
from __future__ import annotations

import time

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_db_connect as kbc


@pytest.fixture(autouse=True)
def _clean_knobs(monkeypatch):
    for name in (
        "HERMES_KANBAN_RESPAWN_BACKOFF_BASE_SECONDS",
        "HERMES_KANBAN_RESPAWN_BACKOFF_MAX_SECONDS",
        "HERMES_KANBAN_MAX_RESPAWNS_PER_WINDOW",
        "HERMES_KANBAN_LAUNCH_FLAP_COOLDOWN_SECONDS",
        "HERMES_KANBAN_LAUNCH_FLAP_MAX_SECONDS",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture()
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    db_path = kb.kanban_db_path(board="default")
    kb._INITIALIZED_PATHS.discard(str(db_path.resolve()))
    kb.init_db()
    return home


@pytest.fixture()
def conn(kanban_home):
    c = kbc.connect()
    yield c
    c.close()


def _make_ready_task(c, assignee="worker-x") -> str:
    tid = kb.create_task(
        c, title="churn probe", body="probe", assignee=assignee, created_by="test",
    )
    row = c.execute("SELECT status FROM tasks WHERE id = ?", (tid,)).fetchone()
    assert row["status"] == "ready", row["status"]
    return tid


def _fail_task(c, tid, error="boom", *, limit=99):
    blocked = kb._record_task_failure(
        c, tid, error, outcome="crashed", failure_limit=limit,
    )
    assert blocked is False
    return tid


def _insert_spawned_events(c, tid, n, *, age_seconds=0):
    for i in range(n):
        kb._append_event(c, tid, "spawned", {"pid": 4000 + i})
    c.commit()
    if age_seconds:
        c.execute(
            "UPDATE task_events SET created_at = ? WHERE task_id = ? "
            "AND kind = 'spawned'",
            (int(time.time()) - age_seconds, tid),
        )
        c.commit()


# ── pure backoff ────────────────────────────────────────────────────────────

def test_backoff_delay_scales_and_caps():
    assert kbd._respawn_backoff_delay(0) == 0
    assert kbd._respawn_backoff_delay(-3) == 0
    assert kbd._respawn_backoff_delay(1) == 60
    assert kbd._respawn_backoff_delay(2) == 120
    assert kbd._respawn_backoff_delay(3) == 240
    assert kbd._respawn_backoff_delay(50) == 3600  # capped at the max


def test_backoff_layer_disabled_by_zero_base(monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_RESPAWN_BACKOFF_BASE_SECONDS", "0")
    assert kbd._respawn_backoff_delay(5) == 0


# ── guard: exponential backoff ──────────────────────────────────────────────

def test_guard_returns_backoff_after_a_recent_failure(conn):
    tid = _make_ready_task(conn)
    _fail_task(conn, tid)
    assert kbd.check_respawn_guard(conn, tid) == "backoff"


def test_guard_allows_spawn_once_backoff_elapses(conn):
    tid = _make_ready_task(conn)
    _fail_task(conn, tid)
    conn.execute(
        "UPDATE tasks SET last_failure_at = ? WHERE id = ?",
        (int(time.time()) - 3600, tid),
    )
    conn.commit()
    assert kbd.check_respawn_guard(conn, tid) is None


# ── guard: windowed max-respawn cap ─────────────────────────────────────────

def test_guard_trips_windowed_spawn_cap(conn):
    tid = _make_ready_task(conn)
    _insert_spawned_events(conn, tid, 6)
    reason = kbd.check_respawn_guard(conn, tid)
    assert reason is not None and reason.startswith("respawn_churn:")


def test_guard_ignores_spawns_outside_the_window(conn):
    tid = _make_ready_task(conn)
    _insert_spawned_events(conn, tid, 6, age_seconds=24 * 3600 + 60)
    assert kbd.check_respawn_guard(conn, tid) is None


def test_churn_layer_disabled_by_zero_cap(conn, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_MAX_RESPAWNS_PER_WINDOW", "0")
    tid = _make_ready_task(conn)
    _insert_spawned_events(conn, tid, 20)
    assert kbd.check_respawn_guard(conn, tid) is None


# ── launch flaps: bounded without charging the card ────────────────────────

def _close_launch_flap_run(c, tid, *, ended_at=None):
    """Close the task's open run the way the dead-worker sweep books a flap.

    Driven through ``_end_run`` rather than a hand-written metadata literal, so a
    change to the serializer (spacing, key order) can never silently stop the
    exclusion logic while this test stays green.
    """
    run_id = kb._end_run(
        c, tid, outcome="crashed", error="died before doing any work",
        metadata={"launch_flap": True},
    )
    assert run_id is not None
    # What ``_reclaim_dead_workers`` does after closing the run: the card goes back
    # to its phase and the claim is released, so the next claim can win.
    c.execute(
        "UPDATE tasks SET status='ready', claim_lock=NULL, claim_expires=NULL, "
        "worker_pid=NULL, worker_started_at=NULL WHERE id=?", (tid,))
    if ended_at is not None:
        c.execute("UPDATE task_runs SET ended_at=? WHERE id=?", (ended_at, run_id))
    c.commit()
    return run_id


def test_launch_flap_is_bounded_by_a_short_backoff_not_a_block(conn):
    """A spawn-path flap ran nothing: the card must not look broken, but the loop
    still needs spacing. Short cooldown, never a strike/quarantine."""
    tid = _make_ready_task(conn)
    kb.claim_task(conn, tid)
    kb._append_event(conn, tid, "spawned", {"pid": 5001}, run_id=kb._current_run_id(conn, tid))
    _close_launch_flap_run(conn, tid)

    assert kbd.check_respawn_guard(conn, tid) == "launch_flap_cooldown"
    task = kb.get_task(conn, tid)
    assert task is not None and task.consecutive_failures == 0

    # Past the cooldown the card spawns again — no backoff, no auth blocker,
    # no recent-success hold.
    conn.execute(
        "UPDATE task_runs SET ended_at = ? WHERE task_id = ? AND outcome='crashed'",
        (int(time.time()) - 3600, tid),
    )
    conn.commit()
    assert kbd.check_respawn_guard(conn, tid) is None


def test_launch_flap_does_not_lift_the_active_pr_guard(conn):
    """A flap says nothing about whether the card's work already landed: a card
    with a landed PR must still be held, or a spawn-path flap re-spawns it into a
    duplicate PR (#t_2b9974b6 review round 1)."""
    tid = _make_ready_task(conn)
    kb.add_comment(
        conn, tid, author="worker-base",
        body="Opened PR https://github.com/acme/repo/pull/792 (commit 8a744671).",
    )
    kb.claim_task(conn, tid)
    kb._append_event(conn, tid, "spawned", {"pid": 7001}, run_id=kb._current_run_id(conn, tid))
    # Park the flap long enough ago that only the PR guard can hold the card.
    _close_launch_flap_run(conn, tid, ended_at=int(time.time()) - 3600)

    assert kbd.check_respawn_guard(conn, tid) == "active_pr"
    # The review lane consumes a PR as its input, so it still spawns.
    assert kbd.check_respawn_guard(conn, tid, lane="review") is None


def test_launch_flap_streak_limit_tracks_the_backoff_cap(monkeypatch):
    """The streak scan depth must cover the point where the cooldown saturates —
    a hard-coded limit only happens to match the default knobs."""
    monkeypatch.setenv("HERMES_KANBAN_LAUNCH_FLAP_COOLDOWN_SECONDS", "1")
    monkeypatch.setenv("HERMES_KANBAN_LAUNCH_FLAP_MAX_SECONDS", str(2 ** 20))
    assert kbd._launch_flap_streak_limit() >= 21
    # Once the cap is reached the answer cannot change, so the scan stops there.
    assert kbd._launch_flap_cooldown(kbd._launch_flap_streak_limit()) == 2 ** 20

    monkeypatch.setenv("HERMES_KANBAN_LAUNCH_FLAP_MAX_SECONDS", "0")
    assert kbd._launch_flap_streak_limit() >= 2


def test_launch_flap_streak_backs_off_exponentially_and_caps(monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_LAUNCH_FLAP_COOLDOWN_SECONDS", "60")
    monkeypatch.setenv("HERMES_KANBAN_LAUNCH_FLAP_MAX_SECONDS", "900")
    assert kbd._launch_flap_cooldown(0) == 0
    assert kbd._launch_flap_cooldown(1) == 60
    assert kbd._launch_flap_cooldown(3) == 240
    assert kbd._launch_flap_cooldown(50) == 900


def test_launch_flaps_do_not_consume_the_respawn_churn_cap(conn):
    """Six flaps in a day must not quarantine the card: the cap counts real spawns."""
    tid = _make_ready_task(conn)
    for i in range(6):
        kb.claim_task(conn, tid)
        run_id = kb._current_run_id(conn, tid)
        kb._append_event(conn, tid, "spawned", {"pid": 6000 + i}, run_id=run_id)
        _close_launch_flap_run(conn, tid)
    # The freshest flap still owes its cooldown, but the churn cap must not fire.
    reason = kbd.check_respawn_guard(conn, tid)
    assert reason is not None and not reason.startswith("respawn_churn:")
    assert reason == "launch_flap_cooldown"

    # Control: real spawns on the same card still trip the cap.
    _insert_spawned_events(conn, tid, 6)
    assert (kbd.check_respawn_guard(conn, tid) or "").startswith("respawn_churn:")
