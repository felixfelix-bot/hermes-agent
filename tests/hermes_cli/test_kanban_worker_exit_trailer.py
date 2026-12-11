"""A dead Kanban worker is booked the same way whichever process notices it.

``_recent_worker_exits`` is filled by ``os.waitpid`` and so only knows children of
the process running the sweep; a per-tick ``hermes kanban dispatch`` process finds it
empty. The worker's own exit trailer in its log is the durable witness the sweep reads
instead, and a tripped protocol-violation budget must hold the card until an operator
unblocks it.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli.quiet_single_query import KANBAN_WORKER_EXIT_TRAILER, exit_single_query


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    monkeypatch.setattr(kb, "_pid_alive", lambda _pid: False)
    kbd._recent_worker_exits.clear()
    kb.init_db()
    return home


def _dead_worker_with_log(conn, tid: str, pid: int, rc: int) -> None:
    """Claim ``tid`` for a worker that already exited ``rc`` and wrote its log — never reaped here."""
    host = kb._claimer_id().split(":", 1)[0]
    kb.claim_task(conn, tid, claimer=f"{host}:w{pid}")
    conn.execute(
        "UPDATE tasks SET worker_pid=?, worker_started_at=NULL, started_at=? WHERE id=?",
        (pid, int(time.time()) - 120, tid),
    )
    conn.commit()
    log = kb.worker_log_path(tid)
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "a", encoding="utf-8") as f:
        f.write(f"the model said something\n\nResume this session with:\n  hermes --resume x\n\n{KANBAN_WORKER_EXIT_TRAILER}{rc}\n")


def _claim_dead_worker(conn, tid: str, pid: int) -> None:
    """Claim ``tid`` for a worker that is gone; the caller owns the log."""
    host = kb._claimer_id().split(":", 1)[0]
    kb.claim_task(conn, tid, claimer=f"{host}:w{pid}")
    conn.execute(
        "UPDATE tasks SET worker_pid=?, worker_started_at=NULL, started_at=? WHERE id=?",
        (pid, int(time.time()) - 120, tid),
    )
    conn.commit()


def _append_run_boundary(tid: str) -> None:
    log = kb.worker_log_path(tid)
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "a", encoding="utf-8") as f:
        f.write(f"{kbd._RUN_START_MARKER}7 started={int(time.time())}\n")


@pytest.mark.parametrize(
    "rc, event, failure_counted",
    [(0, "protocol_violation", False), (kb.KANBAN_RATE_LIMIT_EXIT_CODE, "rate_limited", False)],
)
def test_fresh_process_sweep_books_the_logged_exit_code(kanban_home, rc, event, failure_counted):
    """Empty reap registry + exit trailer in the log: a clean exit is the protocol violation
    (marker, streak, no unified-budget hit) and a 75 is a rate-limit requeue — not a bare
    ``pid N not alive`` crash that counts a failure."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="t", assignee="a")
        _dead_worker_with_log(conn, tid, 70001, rc)

        kbd.detect_crashed_workers(conn)

        ev = conn.execute(
            "SELECT kind FROM task_events WHERE task_id=? ORDER BY id DESC LIMIT 1", (tid,)).fetchone()
        run = conn.execute(
            "SELECT outcome, error, metadata FROM task_runs WHERE task_id=? ORDER BY id DESC LIMIT 1",
            (tid,)).fetchone()
        task = kb.get_task(conn, tid)
        assert ev["kind"] == event
        assert "not alive" not in (run["error"] or "")
        assert task.status == "ready"
        assert task.consecutive_failures == (1 if failure_counted else 0)
        # The decoded rc lands in the run row so quota (75) vs crash stays tellable after
        # the fact even though the worker_output tail is trimmed (#113611).
        assert kb._json_dict(run["metadata"]).get("exit_code") == rc
        if rc == 0:
            assert kb._json_dict(run["metadata"]).get("protocol_violation") is True
            assert kbd._protocol_violation_streak(conn, tid) == 1
            assert KANBAN_WORKER_EXIT_TRAILER not in (run["error"] or "")
        else:
            assert run["outcome"] == "rate_limited"


def test_violation_budget_trip_holds_until_operator_unblock(kanban_home):
    """The third consecutive clean exit trips the violation budget and ``recompute_ready``
    must not promote the card back the same tick (``consecutive_failures`` is still below
    ``failure_limit``); ``unblock_task`` lifts the hold."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="loop", assignee="a")
        for i in range(kbd._PROTOCOL_VIOLATION_FAILURE_LIMIT):
            _dead_worker_with_log(conn, tid, 71000 + i, 0)
            kbd.detect_crashed_workers(conn)
            kb.recompute_ready(conn, failure_limit=10)
        task = kb.get_task(conn, tid)
        assert task.status == "blocked"
        assert task.consecutive_failures < 10

        kb.unblock_task(conn, tid)
        assert kb.get_task(conn, tid).status == "ready"
        kb.recompute_ready(conn, failure_limit=10)
        assert kb.get_task(conn, tid).status == "ready"


def test_plain_budget_trip_still_auto_recovers(kanban_home):
    """A unified-budget trip carries no ``sticky`` marker, so the two recovery paths on main
    survive: raising the dispatcher ``failure_limit`` past the counter promotes the card, and
    ``assign_task`` to a fresh profile (counter reset by design) promotes it too."""
    with kbc.connect() as conn:
        tids = [kb.create_task(conn, title=t, assignee="a") for t in ("raise-limit", "reassign")]
        for tid in tids:
            for i in range(2):
                kbd._record_task_failure(
                    conn, tid, error=f"boom{i}", outcome="crashed", failure_limit=2,
                    release_claim=False, end_run=False,
                )
            assert kb.get_task(conn, tid).status == "blocked"
        assert kb.recompute_ready(conn, failure_limit=2) == 0

        assert kb.recompute_ready(conn, failure_limit=5) == 2
        assert kb.get_task(conn, tids[0]).status == "ready"

        for i in range(2):
            kbd._record_task_failure(
                conn, tids[1], error=f"again{i}", outcome="crashed", failure_limit=2,
                release_claim=False, end_run=False,
            )
        assert kb.get_task(conn, tids[1]).status == "blocked"
        kb.assign_task(conn, tids[1], "other-profile")
        assert kb.recompute_ready(conn, failure_limit=2) == 1
        assert kb.get_task(conn, tids[1]).status == "ready"


def test_exit_single_query_writes_trailer_only_for_kanban_workers(monkeypatch, capsys):
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    with pytest.raises(SystemExit) as exc:
        exit_single_query(1)
    assert exc.value.code == 1
    assert KANBAN_WORKER_EXIT_TRAILER not in capsys.readouterr().err

    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_1")
    with pytest.raises(SystemExit) as exc:
        exit_single_query(kb.KANBAN_RATE_LIMIT_EXIT_CODE)
    assert exc.value.code == kb.KANBAN_RATE_LIMIT_EXIT_CODE
    assert f"{KANBAN_WORKER_EXIT_TRAILER}{kb.KANBAN_RATE_LIMIT_EXIT_CODE}" in capsys.readouterr().err


# --- run boundaries: a previous attempt must never speak for this one ---------

_PROVIDER_WALL = (
    " API call failed after 3 retries: HTTP 503: {\"error\": \"all providers exhausted\n"
    " (flat router)\", \"capacity_exhausted\": true, \"model\": \"glm-5.3\",\n"
    " \"candidates_tried\": [\"opencode_go\", \"ours\"]}\n"
)


def test_clean_exit_on_a_provider_wall_is_rate_limited_not_a_violation(kanban_home):
    """rc=0 with the CLI's provider-capacity envelope as the run's last words is a
    quota outage, not a missing verdict (#t_4744576c run 22): it must requeue without
    spending the violation streak, and the stored reason must name the wall."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="wall", assignee="a")
        _claim_dead_worker(conn, tid, 72001)
        _append_run_boundary(tid)
        log = kb.worker_log_path(tid)
        with open(log, "a", encoding="utf-8") as f:
            f.write(_PROVIDER_WALL + f"\n{KANBAN_WORKER_EXIT_TRAILER}0\n")

        kbd.detect_crashed_workers(conn)

        run = conn.execute(
            "SELECT outcome, error, metadata FROM task_runs WHERE task_id=? ORDER BY id DESC LIMIT 1",
            (tid,)).fetchone()
        assert run["outcome"] == "rate_limited"
        meta = kb._json_dict(run["metadata"])
        assert meta.get("provider_wall") is True
        assert "protocol_violation" not in meta
        task = kb.get_task(conn, tid)
        assert task.status == "ready"
        assert task.consecutive_failures == 0
        assert kbd._protocol_violation_streak(conn, tid) == 0
        assert "capacity wall" in (task.last_failure_error or "")


def test_previous_attempts_provider_wall_is_not_booked_against_this_run(kanban_home):
    """The append-mode log carries the last attempt's failure text. A new spawn that
    died silently must be booked as a launch flap, not as an rc=0 verdict inherited
    from the segment above its boundary."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="stale", assignee="a")
        log = kb.worker_log_path(tid)
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "w", encoding="utf-8") as f:
            f.write(_PROVIDER_WALL + f"\n{KANBAN_WORKER_EXIT_TRAILER}0\n")
        _claim_dead_worker(conn, tid, 72002)
        _append_run_boundary(tid)   # this run: nothing after the boundary

        kbd.detect_crashed_workers(conn)

        run = conn.execute(
            "SELECT outcome, metadata FROM task_runs WHERE task_id=? ORDER BY id DESC LIMIT 1",
            (tid,)).fetchone()
        meta = kb._json_dict(run["metadata"])
        assert meta.get("launch_flap") is True, meta
        assert "provider_wall" not in meta
        task = kb.get_task(conn, tid)
        assert task.status == "ready"
        assert task.consecutive_failures == 0
        assert kbd._protocol_violation_streak(conn, tid) == 0


def test_blank_run_is_a_launch_flap_and_never_charges_the_card(kanban_home):
    """spawned -> dead with zero bytes from this run (#t_55403134 runs 17/18: 8s and
    15s, empty log, booked as a plain crash and struck out 2/2): it must not consume
    the failure budget nor trip the breaker, however many times it repeats."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="flap", assignee="a")
        for i in range(3):
            _claim_dead_worker(conn, tid, 73000 + i)
            _append_run_boundary(tid)
            kbd.detect_crashed_workers(conn)
            assert getattr(kbd.detect_crashed_workers, "_last_auto_blocked", None) == []
            kb.recompute_ready(conn, failure_limit=2)

        task = kb.get_task(conn, tid)
        assert task.status == "ready"
        assert task.block_kind is None
        assert task.consecutive_failures == 0
        assert kbd._protocol_violation_streak(conn, tid) == 0
        runs = conn.execute(
            "SELECT outcome, metadata FROM task_runs WHERE task_id=? AND ended_at IS NOT NULL",
            (tid,)).fetchall()
        assert [r["outcome"] for r in runs] == ["crashed"] * 3
        assert all(kb._json_dict(r["metadata"]).get("launch_flap") is True for r in runs)


def test_a_worker_that_wrote_output_still_spends_the_budget(kanban_home):
    """Control for the launch-flap arm: identical death, but the run printed — so it is
    an ordinary crash and the breaker keeps working (two deaths -> blocked)."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="real-crash", assignee="a")
        for i in range(2):
            _claim_dead_worker(conn, tid, 74000 + i)
            _append_run_boundary(tid)
            with open(kb.worker_log_path(tid), "a", encoding="utf-8") as f:
                f.write("Query: work kanban task\nTraceback: boom\n")
            kbd.detect_crashed_workers(conn)
            kb.recompute_ready(conn, failure_limit=2)
        assert kb.get_task(conn, tid).status == "blocked"


def test_run_tail_ignores_a_previous_segment(kanban_home):
    """``_worker_run_tail`` is the single reader for every diagnosis: it must return
    only the bytes after the last boundary, and None when the log does not exist."""
    with kbc.connect() as conn:
        assert kbd._worker_run_tail("t_missing") is None
        tid = kb.create_task(conn, title="tail", assignee="a")
        kb.worker_log_path(tid).parent.mkdir(parents=True, exist_ok=True)
        with open(kb.worker_log_path(tid), "w", encoding="utf-8") as f:
            f.write("old attempt words\n")
        _append_run_boundary(tid)
        with open(kb.worker_log_path(tid), "a", encoding="utf-8") as f:
            f.write("this attempt words\n")
        assert kbd._worker_run_tail(tid).strip() == "this attempt words"
        assert "old attempt" not in kbd._worker_final_output(tid)


def test_run_start_is_found_across_a_multi_chunk_log(kanban_home):
    """A run segment routinely exceeds one scan chunk (a 2 MiB log with 100 KiB
    segments is normal), so the boundary search must walk back in chunks instead of
    only inspecting the last one — otherwise the previous attempt's verdict comes
    back for every long-running card."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="chunked", assignee="a")
        path = kb.worker_log_path(tid)
        path.parent.mkdir(parents=True, exist_ok=True)
        old = "x" * (kbd._RUN_SCAN_CHUNK_BYTES * 2)
        with open(path, "w", encoding="utf-8") as f:
            f.write(old + "\n")
        _append_run_boundary(tid)
        with open(path, "a", encoding="utf-8") as f:
            f.write("current words\n")
        assert kbd._worker_run_tail(tid).strip() == "current words"


def test_run_boundary_at_a_chunk_edge_requires_a_whole_line(kanban_home):
    """A marker-shaped line truncated at the scan window's later edge must not win
    over the genuine boundary before it: otherwise the offset lands mid-file and the
    segment is nonsense."""
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="edge", assignee="a")
        path = kb.worker_log_path(tid)
        path.parent.mkdir(parents=True, exist_ok=True)
        chunk = kbd._RUN_SCAN_CHUNK_BYTES
        head = f"{kbd._RUN_START_MARKER}44 started=1796971441\n".encode()
        # Pad so a marker-shaped (but unterminated) line sits ~120 bytes before a
        # chunk edge, i.e. inside the lookahead of the later window.
        body = (head
                + b"x" * (chunk - len(head) - 200)
                + b"\n" + kbd._RUN_START_MARKER.encode() + b"45 started=1796973559"
                + b"y" * 400)
        path.write_bytes(body)
        start = kbd._worker_run_start(tid)
        assert start == len(head), start
        assert kbd._worker_run_tail(tid).startswith("x" * 10)


def test_open_worker_log_stamps_the_run_boundary(kanban_home, monkeypatch):
    """The boundary is written at SPAWN, before the child runs: a worker that dies
    during startup must still leave an empty segment, not a dangling previous one."""
    monkeypatch.setattr(kbd, "_rotate_worker_log", lambda *a, **k: None)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="spawn", assignee="a")
        kb.claim_task(conn, tid)
        task = kb.get_task(conn, tid)
        path = kb.worker_log_path(tid)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write("previous attempt\n")
        fh = kbd._open_worker_log(task, None)
        fh.close()
        text = path.read_text(encoding="utf-8")
        assert f"run={task.current_run_id}" in text
        assert kbd._worker_wrote_nothing(tid) is True
        assert kbd._worker_run_silent(tid) is True


def test_a_quoted_marker_is_not_a_run_boundary(kanban_home):
    """The marker is ordinary text: a worker that prints it while editing this
    module must not truncate its own run. Unanchored matching booked such a run as
    a launch flap with its verdict discarded — the defect the boundary fixes,
    reintroduced (#t_2b9974b6 review round 1)."""
    quoted = f'{kbd._RUN_START_MARKER}<id> started=<ts>'
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="quotes-marker", assignee="a")
        _claim_dead_worker(conn, tid, 74001)
        _append_run_boundary(tid)
        log = kb.worker_log_path(tid)
        with open(log, "a", encoding="utf-8") as f:
            f.write(
                'I patched the dispatcher and ran the tests.\n'
                f'   _RUN_START_MARKER = "{quoted}"\n'
            )
        assert kbd._worker_run_tail(tid).startswith("I patched the dispatcher")
        assert kbd._worker_wrote_nothing(tid) is False

        kbd.detect_crashed_workers(conn)

        run = conn.execute(
            "SELECT outcome, metadata FROM task_runs WHERE task_id=? ORDER BY id DESC LIMIT 1",
            (tid,)).fetchone()
        meta = kb._json_dict(run["metadata"])
        assert meta.get("launch_flap") is None, meta
        assert run["outcome"] == "crashed"
        assert kb.get_task(conn, tid).consecutive_failures == 1


def test_run_boundary_is_line_initial_after_a_mid_line_segment(kanban_home, monkeypatch):
    """A previous segment that ended WITHOUT a newline must not swallow the new
    boundary: `^`-anchored matching would miss it, fall back to offset 0, and read
    a multi-byte log as this run's output (the stale-verdict bug)."""
    monkeypatch.setattr(kbd, "_rotate_worker_log", lambda *a, **k: None)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="mid-line", assignee="a")
        kb.claim_task(conn, tid)
        task = kb.get_task(conn, tid)
        path = kb.worker_log_path(tid)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write("previous attempt left this line wide open")   # no trailing \n
        fh = kbd._open_worker_log(task, None)
        fh.close()
        assert kbd._worker_wrote_nothing(tid) is True
        start = kbd._worker_run_start(tid)
        assert start is not None and start > 0
        with open(path, "a", encoding="utf-8") as f:
            f.write("current words\n")
        assert kbd._worker_run_tail(tid).strip() == "current words"
