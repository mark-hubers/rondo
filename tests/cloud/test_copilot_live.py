# SPDX-FileCopyrightText: 2026 Mark Hubers
# SPDX-License-Identifier: MIT
"""Live contract test for the Copilot CLI provider — REQ-109 reqs 326-334.

VER-001 verification matrix. tests/unit/test_copilot_adapter.py runs a fake
wrapper, so it cannot notice the REAL wrapper changing its flags. This is the
one unmocked test that pins the real shape: the flags the adapter sends are
flags the installed wrapper still accepts, and the answer comes back on stdout.

Run: pytest -m cloud tests/cloud/test_copilot_live.py -v
Cost: one low-tier Copilot request from the seat's quota. $0 Rondo can see.
Never runs in normal pytest (the cloud marker is excluded in pyproject.toml).
Skips when the wrapper is not on PATH.
"""

from __future__ import annotations

import pytest

from rondo.adapters.copilot import build_copilot_adapter

pytestmark = pytest.mark.cloud


def test_real_wrapper_accepts_the_adapter_flags_and_answers() -> None:
    """A tiny prompt goes through the installed wrapper and comes back as text."""
    adapter = build_copilot_adapter()
    if not adapter.health():
        pytest.skip(f"Copilot wrapper not on PATH: {adapter.command}")

    result = adapter.dispatch(
        prompt="Reply with exactly the three words: PIPE IS OK",
        model="low",
        read_timeout=180,
    )

    assert result.status == "done", f"{result.error_code}: {result.error_message}"
    assert "PIPE IS OK" in result.raw_output
    assert result.exit_code == 0
    assert result.cost_usd == 0.0
    assert result.auth_mode == "cli"
    # -- the shape the wrapper was called with (req 327, 328, 329)
    assert "--tier" in result.command_sent
    assert "--quiet" in result.command_sent
    assert "--write" not in result.command_sent


# -- sig: mgh-6201.cd.bd955f.075d.305d9f
