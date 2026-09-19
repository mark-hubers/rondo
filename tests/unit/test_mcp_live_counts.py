# SPDX-FileCopyrightText: 2026 Mark Hubers
# SPDX-License-Identifier: MIT
"""rondo_run_status reports live per-task progress while a background dispatch runs.

Before 2026-09-18 the counts seeded at start (0 done, N pending) never changed until
the whole round returned; a 346-task round showed 0 done for 40 minutes. The fix
reads the audit trail's INTENT/OUTCOME records for the round. Records carry the
dispatch id as request_id (the worker binds it), so a concurrent run of the same
round cannot contaminate the counts; records without one fall back to name + time.

VER-001 verification matrix: live counts, request_id correlation, unknown statuses.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from rondo.mcp_dispatch import _background_results, _live_counts, rondo_run_status

DID = "test-live-counts"


def _audit_line(round_name: str, task: str, status: str, dispatched_at: str, rid: str = "") -> str:
    return json.dumps(
        {
            "dispatch_id": f"dsp_{task}",
            "request_id": rid,
            "round_name": round_name,
            "task_name": task,
            "status": status,
            "dispatched_at": dispatched_at,
            "model": "x",
        }
    )


@pytest.fixture
def running_entry(tmp_path: Path) -> str:
    """Seed a running background entry and an audit trail with mixed task states."""
    started = datetime.now(UTC) - timedelta(minutes=5)
    started_at = started.isoformat()
    later = (started + timedelta(minutes=1)).isoformat()
    earlier = (started - timedelta(days=1)).isoformat()  # -- a previous run of the same round
    audit_dir = Path(os.environ["RONDO_TEST_DIR"]) / "audit"
    audit_dir.mkdir(parents=True, exist_ok=True)
    (audit_dir / "rondo_audit.jsonl").write_text(
        "\n".join(
            [
                _audit_line("r-live", "t1", "INTENT", earlier),
                _audit_line("r-live", "t1", "done", earlier),  # -- old run, no request id: excluded by time
                _audit_line("r-live", "t1", "INTENT", later, DID),
                _audit_line("r-live", "t1", "done", later, DID),
                _audit_line("r-live", "t2", "INTENT", later, DID),
                _audit_line("r-live", "t2", "error", later, DID),
                _audit_line("r-live", "t3", "INTENT", later, DID),  # -- still running
                _audit_line("r-live", "t4", "done", later, "mcp-other-run"),  # -- concurrent run of the same round
                _audit_line("r-live", "t4", "weird", later, DID),  # -- unknown status: ignored
                _audit_line("other-round", "t4", "done", later),  # -- different round
                "not json at all",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    _background_results[DID] = {
        "schema_version": "2",
        "status": "running",
        "dispatch_id": DID,
        "round_name": "r-live",
        "started_at": started_at,
        "tasks": [{"name": n, "status": "pending"} for n in ("t1", "t2", "t3", "t4")],
        "done_count": 0,
        "error_count": 0,
        "partial_count": 0,
        "pending_count": 4,
        "total_cost_usd": 0.0,
        "duration_sec": 0.0,
        "dry_run": False,
    }
    yield DID
    _background_results.pop(DID, None)


class TestLiveCounts:
    def test_brief_shows_finished_tasks_while_running(self, running_entry: str) -> None:
        out = json.loads(rondo_run_status(running_entry, brief=True))
        assert out == {"status": "running", "done_count": 1, "error_count": 1, "pending_count": 2}

    def test_heartbeat_uses_live_numbers(self, running_entry: str) -> None:
        out = json.loads(rondo_run_status(running_entry, heartbeat=True))
        assert out == {"s": "w", "d": 1, "e": 1, "p": 2}

    def test_full_status_marks_each_task(self, running_entry: str) -> None:
        out = json.loads(rondo_run_status(running_entry))
        by_name = {t["name"]: t["status"] for t in out["tasks"]}
        assert by_name == {"t1": "done", "t2": "error", "t3": "in_progress", "t4": "pending"}

    def test_stored_entry_is_not_mutated(self, running_entry: str) -> None:
        rondo_run_status(running_entry, brief=True)
        assert _background_results[running_entry]["done_count"] == 0
        assert _background_results[running_entry]["tasks"][0]["status"] == "pending"

    def test_finished_dispatch_is_left_alone(self, running_entry: str) -> None:
        _background_results[running_entry]["status"] = "done"
        _background_results[running_entry]["done_count"] = 4
        out = json.loads(rondo_run_status(running_entry, brief=True))
        assert out["done_count"] == 4


def test_unicode_round_name_survives_the_json_escaped_prefilter(tmp_path: Path) -> None:
    audit_dir = Path(os.environ["RONDO_TEST_DIR"]) / "audit"
    audit_dir.mkdir(parents=True, exist_ok=True)
    started_at = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    later = datetime.now(UTC).isoformat()
    (audit_dir / "rondo_audit.jsonl").write_text(
        _audit_line("révision", "t1", "done", later, "mcp-u") + "\n", encoding="utf-8"
    )
    live = _live_counts(
        {"dispatch_id": "mcp-u", "round_name": "révision", "started_at": started_at, "tasks": [{"name": "t1"}]}
    )
    assert live and live["done_count"] == 1


def test_live_counts_without_audit_or_round_name_is_none(tmp_path: Path) -> None:
    assert _live_counts({"round_name": "", "started_at": "x", "tasks": [{"name": "a"}]}) is None
    assert (
        _live_counts({"round_name": "r", "started_at": datetime.now(UTC).isoformat(), "tasks": [{"name": "a"}]}) is None
    ), "no audit file yet -> None, not a crash"


# -- sig: mgh-6201.cd.bd955f.ac49.47a707
