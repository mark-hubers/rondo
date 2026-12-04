# SPDX-FileCopyrightText: 2026 Mark Hubers
# SPDX-License-Identifier: MIT
"""CopilotAdapter: GitHub Copilot as a CLI provider — REQ-109 reqs 326-334.

VER-001 verification matrix. The first adapter that runs a subprocess instead
of an HTTP call, so the seams are different from every other adapter test:

  - The wrapper command is REAL in these tests: a small shell script written
    into tmp_path and actually executed. Nothing about subprocess is mocked,
    so argv, working directory, stdin and the kill-on-timeout are all proven
    against a real child process.
  - The circuit breaker IS faked (same seam as test_ollama_reliability_cursor)
    so no test reads or writes the real breaker state file.
  - No test calls Copilot. The live canary is tests/cloud/test_copilot_live.py.

What each block pins:
  326  routed by `copilot:`, one subprocess, no API key lookup
  327  tier words pass through to the wrapper; Rondo names no Copilot model
  328  empty working directory, prompt handed over as a file
  329  no write flag, stdin closed, environment untouched
  330  error mapping + breaker + no retry
  331  time limit from the req 212 chain
  332  cost 0.0, auth_mode "cli"
  333  health = command on PATH, no model call
  334  accepted everywhere a provider name is
"""

from __future__ import annotations

import json
import os
import stat
import time
from pathlib import Path
from typing import Any

import pytest

import rondo.adapters.copilot as cp
from rondo.adapters.copilot import CopilotAdapter
from rondo.engine import (
    ERR_EMPTY_RESPONSE,
    ERR_PROVIDER_DOWN,
    ERR_SUBPROCESS,
    ERR_TIMEOUT,
)
from rondo.provider_base import ProviderAdapter


class _FakeBreaker:
    """Injectable circuit breaker — records calls so a test can assert usage."""

    def __init__(self, *, open_: bool = False) -> None:
        self._open = open_
        self.failures: list[str] = []
        self.successes: list[str] = []

    def is_open(self, provider: str) -> bool:  # noqa: ARG002
        return self._open

    def record_failure(self, provider: str) -> None:
        self.failures.append(provider)

    def record_success(self, provider: str) -> None:
        self.successes.append(provider)


@pytest.fixture
def breaker(monkeypatch: pytest.MonkeyPatch) -> _FakeBreaker:
    """A closed fake breaker wired into the adapter module."""
    fake = _FakeBreaker()
    monkeypatch.setattr(cp, "get_circuit_breaker", lambda: fake)
    return fake


def _make_wrapper(tmp_path: Path, body: str) -> tuple[str, Path]:
    """Write a real, executable stand-in for copilot-ask. Returns (path, record dir).

    The script records what it was given into the record dir, then runs `body`.
    The record dir is baked into the script text, not passed by environment:
    req 329 says the adapter must not touch the environment, and a test that
    needed an env var to work could not prove that.
    """
    rec = tmp_path / "rec"
    rec.mkdir()
    script = tmp_path / "fake-copilot-ask"
    script.write_text(
        "#!/bin/sh\n"
        f'REC="{rec}"\n'
        'printf "%s\\n" "$@" > "$REC/argv"\n'
        'pwd -P > "$REC/cwd"\n'
        'ls -A > "$REC/ls"\n'
        'if read -r _line; then echo OPEN > "$REC/stdin"; else echo CLOSED > "$REC/stdin"; fi\n'
        'env > "$REC/env"\n'
        "prev=\n"
        'for a in "$@"; do\n'
        '   if [ "$prev" = "--file" ]; then cp "$a" "$REC/prompt"; fi\n'
        '   prev="$a"\n'
        "done\n"
        f"{body}\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return str(script), rec


def _argv(rec: Path) -> list[str]:
    return (rec / "argv").read_text(encoding="utf-8").splitlines()


# -- ──────────────────────────────────────────────────────────────
# --  req 326: it is a ProviderAdapter and needs no key
# -- ──────────────────────────────────────────────────────────────


def test_is_a_provider_adapter() -> None:
    """Req326 + req 001: CopilotAdapter implements the adapter base class."""
    assert issubclass(CopilotAdapter, ProviderAdapter)
    assert CopilotAdapter().name == "copilot"


def test_default_command_is_copilot_ask() -> None:
    """Req326: the wrapper defaults to copilot-ask and is overridable."""
    assert CopilotAdapter().command == "copilot-ask"
    assert CopilotAdapter(command="/opt/x/my-wrapper").command == "/opt/x/my-wrapper"


def test_module_never_looks_up_an_api_key() -> None:
    """Req326: there is no key to load, so the key loader is never imported."""
    source = Path(cp.__file__).read_text(encoding="utf-8")
    assert "load_api_key" not in source


# -- ──────────────────────────────────────────────────────────────
# --  req 327: tier words pass through, Rondo names no model
# -- ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("high", ["--tier", "high"]),
        ("default", ["--tier", "mid"]),
        ("low", ["--tier", "low"]),
        ("", ["--tier", "mid"]),
        ("some-exact-model-9", ["--model", "some-exact-model-9"]),
    ],
)
def test_model_selection_args(tmp_path: Path, breaker: _FakeBreaker, model: str, expected: list[str]) -> None:
    """Req327: a tier becomes --tier, anything else becomes --model, verbatim."""
    command, rec = _make_wrapper(tmp_path, "echo ANSWER")
    result = CopilotAdapter(command=command).dispatch(prompt="hi", model=model)
    assert result.status == "done", result.error_message
    argv = _argv(rec)
    idx = argv.index(expected[0])
    assert argv[idx : idx + 2] == expected
    # -- exactly one of the two selectors, never both
    assert ("--tier" in argv) != ("--model" in argv)


def test_a_tier_word_is_never_sent_as_a_model_name(tmp_path: Path, breaker: _FakeBreaker) -> None:
    """Req327 + req 325: `--model high` must never happen."""
    command, rec = _make_wrapper(tmp_path, "echo ANSWER")
    for tier in ("high", "default", "low"):
        CopilotAdapter(command=command).dispatch(prompt="hi", model=tier)
        assert "--model" not in _argv(rec)


# -- ──────────────────────────────────────────────────────────────
# --  req 328: empty working directory, prompt as a file
# -- ──────────────────────────────────────────────────────────────


def test_runs_in_an_empty_directory_that_is_removed(tmp_path: Path, breaker: _FakeBreaker) -> None:
    """Req328: the child's working directory is empty, new, and gone afterwards."""
    command, rec = _make_wrapper(tmp_path, "echo ANSWER")
    CopilotAdapter(command=command).dispatch(prompt="hi", model="low")
    child_cwd = Path((rec / "cwd").read_text(encoding="utf-8").strip())
    assert (rec / "ls").read_text(encoding="utf-8").strip() == ""
    assert child_cwd != Path.cwd().resolve()
    assert not child_cwd.exists()
    # -- and the wrapper is pointed at that same directory with -C
    argv = _argv(rec)
    assert Path(argv[argv.index("-C") + 1]).resolve() == child_cwd


def test_prompt_travels_as_a_file_not_on_the_command_line(tmp_path: Path, breaker: _FakeBreaker) -> None:
    """Req328: the prompt text is in the --file, and nowhere in argv."""
    command, rec = _make_wrapper(tmp_path, "echo ANSWER")
    prompt = "PROMPT-MARK line one\nline two with 'quotes' and $dollars"
    CopilotAdapter(command=command).dispatch(prompt=prompt, model="low")
    assert (rec / "prompt").read_text(encoding="utf-8") == prompt
    assert not any("PROMPT-MARK" in arg for arg in _argv(rec))
    # -- the prompt file is not inside the working directory (it stays empty)
    argv = _argv(rec)
    prompt_file = Path(argv[argv.index("--file") + 1])
    assert not prompt_file.exists()


# -- ──────────────────────────────────────────────────────────────
# --  req 329: read-only, stdin closed, environment untouched
# -- ──────────────────────────────────────────────────────────────


def test_never_passes_a_write_or_open_everything_flag(tmp_path: Path, breaker: _FakeBreaker) -> None:
    """Req329: no flag that lets the wrapper edit files or widen access."""
    command, rec = _make_wrapper(tmp_path, "echo ANSWER")
    CopilotAdapter(command=command).dispatch(prompt="hi", model="high")
    forbidden = {"--write", "--yolo", "--allow-all", "--allow-all-paths", "--allow-all-urls", "--add-dir", "--raw"}
    assert forbidden.isdisjoint(_argv(rec))


def test_stdin_is_closed(tmp_path: Path, breaker: _FakeBreaker) -> None:
    """Req329: the Copilot CLI blocks forever on an open stdin."""
    command, rec = _make_wrapper(tmp_path, "echo ANSWER")
    CopilotAdapter(command=command).dispatch(prompt="hi", model="low")
    assert (rec / "stdin").read_text(encoding="utf-8").strip() == "CLOSED"


def test_environment_is_passed_through_unchanged(
    tmp_path: Path, breaker: _FakeBreaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Req329: nothing added, changed or removed. CLAUDECODE in particular stays."""
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("RONDO_TEST_PASSTHROUGH", "kept-as-is")
    command, rec = _make_wrapper(tmp_path, "echo ANSWER")
    CopilotAdapter(command=command).dispatch(prompt="hi", model="low")
    child_env = dict(
        line.split("=", 1) for line in (rec / "env").read_text(encoding="utf-8").splitlines() if "=" in line
    )
    assert child_env.get("CLAUDECODE") == "1"
    assert child_env.get("RONDO_TEST_PASSTHROUGH") == "kept-as-is"
    # -- the shell sets these three itself; everything else must match the parent
    shell_owned = {"PWD", "OLDPWD", "SHLVL", "_"}
    parent = {k: v for k, v in os.environ.items() if k not in shell_owned and "\n" not in v}
    child = {k: v for k, v in child_env.items() if k not in shell_owned}
    assert {k: child.get(k) for k in parent} == parent
    assert set(child) - set(parent) == set()


# -- ──────────────────────────────────────────────────────────────
# --  req 332: result shape
# -- ──────────────────────────────────────────────────────────────


def test_success_result_shape(tmp_path: Path, breaker: _FakeBreaker) -> None:
    """Req332 + req 004: done, the wrapper's text, cost 0.0, auth_mode cli."""
    command, _rec = _make_wrapper(tmp_path, 'printf "first line\\nsecond line\\n"')
    result = CopilotAdapter(command=command).dispatch(prompt="hi", model="high", task_name="t1")
    assert result.status == "done"
    assert result.task_name == "t1"
    assert result.raw_output == "first line\nsecond line"
    assert result.cost_usd == 0.0
    assert result.auth_mode == "cli"
    assert result.model == "high"
    assert result.exit_code == 0
    assert result.duration_sec > 0
    assert result.command_sent[0] == command
    assert breaker.successes == ["copilot"]
    assert breaker.failures == []


def test_blank_model_is_reported_as_default(tmp_path: Path, breaker: _FakeBreaker) -> None:
    """Req327: a blank `copilot:` is the default tier, and the result says so."""
    command, _rec = _make_wrapper(tmp_path, "echo ANSWER")
    result = CopilotAdapter(command=command).dispatch(prompt="hi", model="")
    assert result.model == "default"


# -- ──────────────────────────────────────────────────────────────
# --  req 330: error mapping, breaker, no retry
# -- ──────────────────────────────────────────────────────────────


def test_missing_wrapper_is_provider_down(tmp_path: Path, breaker: _FakeBreaker) -> None:
    """Req330: a command that is not on PATH is ERR_PROVIDER_DOWN, not a crash."""
    result = CopilotAdapter(command=str(tmp_path / "no-such-wrapper")).dispatch(prompt="hi", model="low")
    assert result.status == "error"
    assert result.error_code == ERR_PROVIDER_DOWN
    assert "no-such-wrapper" in (result.error_message or "")
    assert breaker.failures == ["copilot"]


def test_non_zero_exit_is_err_subprocess(tmp_path: Path, breaker: _FakeBreaker) -> None:
    """Req330: exit code and the tail of the output are both surfaced."""
    command, _rec = _make_wrapper(tmp_path, 'echo "partial text"; echo "-ERROR- boom at the end"; exit 7')
    result = CopilotAdapter(command=command).dispatch(prompt="hi", model="low")
    assert result.status == "error"
    assert result.error_code == ERR_SUBPROCESS
    assert result.exit_code == 7
    assert "7" in (result.error_message or "")
    assert "boom at the end" in (result.error_message or "")
    # -- partial output is kept, never thrown away (honesty engineering)
    assert "partial text" in result.raw_output
    assert breaker.failures == ["copilot"]


def test_empty_output_with_exit_zero_is_empty_response(tmp_path: Path, breaker: _FakeBreaker) -> None:
    """Req330 + req 070: a provider that returned nothing has not done the task."""
    command, _rec = _make_wrapper(tmp_path, 'printf "   \\n\\n"')
    result = CopilotAdapter(command=command).dispatch(prompt="hi", model="low")
    assert result.status == "error"
    assert result.error_code == ERR_EMPTY_RESPONSE
    assert breaker.failures == ["copilot"]


def test_open_breaker_runs_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Req330: breaker OPEN means ERR_PROVIDER_DOWN and the wrapper is never started."""
    monkeypatch.setattr(cp, "get_circuit_breaker", lambda: _FakeBreaker(open_=True))
    command, rec = _make_wrapper(tmp_path, "echo ANSWER")
    result = CopilotAdapter(command=command).dispatch(prompt="hi", model="low")
    assert result.status == "error"
    assert result.error_code == ERR_PROVIDER_DOWN
    assert "breaker" in (result.error_message or "").lower()
    assert not (rec / "argv").exists()


def test_a_failed_run_is_not_retried(tmp_path: Path, breaker: _FakeBreaker) -> None:
    """Req330 + req 213: one dispatch is one subprocess, pass or fail."""
    command, rec = _make_wrapper(tmp_path, 'echo x >> "$REC/runs"; exit 3')
    CopilotAdapter(command=command).dispatch(prompt="hi", model="low")
    assert (rec / "runs").read_text(encoding="utf-8").count("x") == 1


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def test_timeout_kills_the_whole_process_tree(tmp_path: Path, breaker: _FakeBreaker) -> None:
    """Req330 + 331: ERR_TIMEOUT, and the wrapper's own child dies too.

    The real wrapper is a shell script that starts the copilot binary. Killing
    only the shell would leave copilot running and spending quota with nobody
    reading the answer, so the grandchild is what this test watches.
    """
    command, rec = _make_wrapper(tmp_path, 'sleep 60 &\necho $! > "$REC/grandchild"\nwait')
    start = time.monotonic()
    result = CopilotAdapter(command=command).dispatch(prompt="hi", model="low", read_timeout=1)
    elapsed = time.monotonic() - start
    assert result.status == "error"
    assert result.error_code == ERR_TIMEOUT
    assert elapsed < 20
    grandchild = int((rec / "grandchild").read_text(encoding="utf-8").strip())
    deadline = time.monotonic() + 5
    while _pid_alive(grandchild) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _pid_alive(grandchild)
    assert breaker.failures == ["copilot"]


def test_time_limit_follows_the_req_212_chain(monkeypatch: pytest.MonkeyPatch) -> None:
    """Req331: per-dispatch read_timeout wins; otherwise the thinking/high default."""
    seen: list[dict[str, Any]] = []

    def _fake_resolve(**kwargs: Any) -> int:
        seen.append(kwargs)
        return 42

    monkeypatch.setattr(cp, "resolve_read_timeout", _fake_resolve)
    assert CopilotAdapter().time_limit_sec() == 42
    assert CopilotAdapter().time_limit_sec(read_timeout=7, effort="max") == 42
    assert seen[0] == {"thinking": True, "effort": "high", "per_dispatch": None}
    assert seen[1] == {"thinking": True, "effort": "max", "per_dispatch": 7}


# -- ──────────────────────────────────────────────────────────────
# --  req 333: health and models
# -- ──────────────────────────────────────────────────────────────


def test_health_is_command_on_path_and_calls_no_model(tmp_path: Path) -> None:
    """Req333: health() resolves the command and never runs it."""
    command, rec = _make_wrapper(tmp_path, "echo ANSWER")
    assert CopilotAdapter(command=command).health() is True
    assert not (rec / "argv").exists()
    assert CopilotAdapter(command=str(tmp_path / "no-such-wrapper")).health() is False


def test_models_are_the_three_tier_words() -> None:
    """Req333 + 327: Rondo lists tiers, because it holds no Copilot model names."""
    assert CopilotAdapter().models() == ["high", "default", "low"]


# -- ──────────────────────────────────────────────────────────────
# --  req 334: accepted everywhere a provider name is
# -- ──────────────────────────────────────────────────────────────


def test_parse_model_keeps_tier_words_for_copilot(caplog: pytest.LogCaptureFixture) -> None:
    """Req334 + 327: copilot:<tier> is NOT resolved from config, and logs no warning."""
    from rondo.providers import parse_model

    with caplog.at_level("WARNING"):
        assert parse_model("copilot:high") == ("copilot", "high")
        assert parse_model("copilot:default") == ("copilot", "default")
        assert parse_model("copilot:low") == ("copilot", "low")
        assert parse_model("copilot:") == ("copilot", "")
        assert parse_model("copilot:some-exact-model-9") == ("copilot", "some-exact-model-9")
    assert "not configured" not in caplog.text


def test_get_provider_routes_copilot() -> None:
    """Req334: the copilot: prefix reaches a CopilotAdapter."""
    from rondo.providers import get_provider

    assert isinstance(get_provider("copilot:high"), CopilotAdapter)
    assert isinstance(get_provider("copilot:"), CopilotAdapter)


def test_factory_builds_copilot_without_a_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Req334 + 326: get_adapter('copilot') works with no key and never asks for one."""
    import rondo.adapters.auth as auth
    from rondo.adapters.factory import get_adapter

    def _must_not_be_called(_provider: str) -> str:
        raise AssertionError("load_api_key was called for copilot")

    monkeypatch.setattr(auth, "load_api_key", _must_not_be_called)
    assert isinstance(get_adapter("copilot"), CopilotAdapter)


def test_factory_reads_the_command_from_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """Req326: `[providers.copilot] command` overrides the default wrapper."""
    import rondo.config as config
    from rondo.adapters.factory import get_adapter

    monkeypatch.setattr(
        config, "get_rondo_config", lambda *_a, **_k: {"providers": {"copilot": {"command": "/x/wrap"}}}
    )
    adapter = get_adapter("copilot")
    assert isinstance(adapter, CopilotAdapter)
    assert adapter.command == "/x/wrap"


@pytest.mark.parametrize("tier", ["high", "default", "low"])
def test_bare_copilot_name_becomes_copilot_tier(tier: str) -> None:
    """Req334: bare `copilot` in a provider list resolves to copilot:<tier>."""
    from rondo.mcp_compose import _normalize_provider_model

    assert _normalize_provider_model("copilot", tier=tier) == f"copilot:{tier}"


def test_explicit_copilot_model_is_left_alone() -> None:
    """Req334: an already-explicit copilot:... string is not rewritten."""
    from rondo.mcp_compose import _normalize_provider_model

    assert _normalize_provider_model("copilot:low", tier="high") == "copilot:low"
    assert _normalize_provider_model("copilot:some-exact-model-9") == "copilot:some-exact-model-9"


def test_rondo_models_lists_copilot() -> None:
    """Req334: discovery shows the provider, its routing form, and who pays."""
    from rondo.mcp_tools import rondo_models

    providers = {p["name"]: p for p in json.loads(rondo_models())["providers"]}
    assert "copilot" in providers
    entry = providers["copilot"]
    assert entry["routing"] == "copilot:<tier|model>"
    assert entry["models"] == ["high", "default", "low"]
    assert "not tracked" in entry["cost"]


# -- ──────────────────────────────────────────────────────────────
# --  Found by cross-model review of this change, 2026-12-03.
# --  Each test below failed before its fix.
# -- ──────────────────────────────────────────────────────────────


def test_timeout_kills_a_child_that_ignores_sigterm_and_keeps_its_output(
    tmp_path: Path, breaker: _FakeBreaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Req330: the wrapper dying on SIGTERM is not proof its children died.

    The wrapper here exits on SIGTERM. Its child ignores SIGTERM and holds the
    output pipe open. Before the fix the child lived on, and what it had
    already printed was thrown away.
    """
    monkeypatch.setattr(cp, "_KILL_GRACE_SEC", 0.5)
    body = '(trap "" TERM; echo PARTIAL-OUTPUT; sleep 60) &\necho $! > "$REC/grandchild"\nwait'
    command, rec = _make_wrapper(tmp_path, body)
    start = time.monotonic()
    result = CopilotAdapter(command=command).dispatch(prompt="hi", model="low", read_timeout=1)
    elapsed = time.monotonic() - start
    grandchild = int((rec / "grandchild").read_text(encoding="utf-8").strip())
    deadline = time.monotonic() + 3
    while _pid_alive(grandchild) and time.monotonic() < deadline:
        time.sleep(0.05)
    still_alive = _pid_alive(grandchild)
    if still_alive:
        os.kill(grandchild, 9)  # -- do not leave it behind when the test fails
    assert not still_alive
    assert result.error_code == ERR_TIMEOUT
    assert "PARTIAL-OUTPUT" in result.raw_output
    assert elapsed < 15


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("copilot:", ["--tier", "mid"]),
        ("copilot:low", ["--tier", "low"]),
        ("copilot:some-exact-model-9", ["--model", "some-exact-model-9"]),
    ],
)
def test_a_model_that_still_carries_the_prefix_is_unwrapped(
    tmp_path: Path, breaker: _FakeBreaker, model: str, expected: list[str]
) -> None:
    """Req327: a caller that hands over `copilot:` whole must not send it as a model name.

    The dispatch front doors fall back to the full routing string when the
    part after the colon is blank, so `copilot:` used to arrive as
    `--model copilot:`.
    """
    command, rec = _make_wrapper(tmp_path, "echo answer")
    result = CopilotAdapter(command=command).dispatch(prompt="hi", model=model)
    assert result.status == "done"
    assert _argv(rec)[-2:] == expected


def _write_copilot_only_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A config whose only provider is copilot, with no model keys (the real shape)."""
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        "[cloud]\n"
        "default_count = 1\n"
        "[cloud.profiles.review]\n"
        'providers = ["copilot"]\n'
        "[providers.copilot]\n"
        "enabled = true\n"
        'command = "copilot-ask"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("RONDO_CONFIG", str(cfg))


@pytest.mark.parametrize("tier", ["low", "default", "high"])
def test_rondo_cloud_sends_the_tier_that_was_asked_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tier: str
) -> None:
    """Req334: `rondo_cloud(tier=T)` reaches Copilot as copilot:T.

    It used to drop the tier on the way to multi-review, whose own default is
    high. A low-tier request quietly spent a high-tier Copilot request.
    """
    from rondo.mcp_tools import rondo_cloud

    _write_copilot_only_config(tmp_path, monkeypatch)
    raw = rondo_cloud(prompt="x", profile="review", tier=tier, count=1, dry_run=True)
    assert f"copilot:{tier}" in raw
    for other in {"low", "default", "high"} - {tier}:
        assert f"copilot:{other}" not in raw


def test_rondo_review_file_sends_the_tier_that_was_asked_for(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Req334: same drop, in rondo_review_file, for a bare `copilot` in the list."""
    from rondo.mcp_compose import rondo_review_file

    _write_copilot_only_config(tmp_path, monkeypatch)
    target = tmp_path / "f.py"
    target.write_text("x = 1\n", encoding="utf-8")
    raw = rondo_review_file(path=str(target), providers='["copilot"]', tier="low", dry_run=True)
    assert "copilot:low" in raw
    assert "copilot:high" not in raw


def test_multi_review_never_retries_copilot() -> None:
    """Req330: never retried, and that includes multi-review's serial retry pass.

    A missing wrapper is ERR_PROVIDER_DOWN, which that pass retries for the
    HTTP providers. An HTTP provider is still retried.
    """
    from rondo.mcp_compose import _RETRYABLE_PROVIDER_ERRORS, _multi_review_serial_retry

    calls: list[str] = []

    def _dispatch(provider: str) -> dict[str, Any]:
        calls.append(provider)
        return {"status": "error", "error_code": ERR_PROVIDER_DOWN}

    results: dict[str, dict[str, Any]] = {
        "copilot:low": {"status": "error", "error_code": ERR_PROVIDER_DOWN, "attempt": 1},
        "gemini:some-model": {"status": "error", "error_code": ERR_PROVIDER_DOWN, "attempt": 1},
    }
    _multi_review_serial_retry(list(results), results, set(_RETRYABLE_PROVIDER_ERRORS), _dispatch)
    assert calls == ["gemini:some-model"]
    assert results["copilot:low"]["attempt"] == 1


@pytest.mark.parametrize("tier", ["low", "default", "high"])
def test_cli_review_sends_the_tier_that_was_asked_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tier: str
) -> None:
    """Req334: `rondo review FILE --providers copilot --tier T` resolves to copilot:T.

    The third caller with the same drop (round 2 of the review found it).
    """
    from rondo.cli_commands.review import _resolve_review_providers

    _write_copilot_only_config(tmp_path, monkeypatch)
    assert _resolve_review_providers("copilot", tier) == [f"copilot:{tier}"]


def test_doctor_does_not_ask_copilot_for_an_api_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Req326: Copilot has no key. `rondo doctor` must not report one as missing.

    It checks what req 333 says health is: the wrapper command on PATH.
    """
    import rondo.doctor as doctor

    wrapper = tmp_path / "my-wrapper"
    wrapper.write_text("#!/bin/sh\n", encoding="utf-8")
    wrapper.chmod(0o755)
    cfg = {"providers": {"copilot": {"enabled": True, "command": str(wrapper)}}}
    monkeypatch.setattr("rondo.config.get_rondo_config", lambda: cfg)
    row = doctor._check_provider_keys()
    assert row.result == "PASS", row
    assert "MISSING" not in row.detail

    cfg["providers"]["copilot"]["command"] = str(tmp_path / "not-there")
    row = doctor._check_provider_keys()
    assert row.result == "FAIL", row
    assert "copilot" in row.detail
    assert "key" not in row.fix.lower()


def test_output_that_is_not_valid_utf8_is_still_a_result(tmp_path: Path, breaker: _FakeBreaker) -> None:
    """Req330: one bad byte in the wrapper's output must not turn into an exception.

    It used to raise UnicodeDecodeError out of dispatch(), and the text
    before the bad byte was lost.
    """
    command, _rec = _make_wrapper(tmp_path, "printf 'GOOD-TEXT \\377 MORE'")
    result = CopilotAdapter(command=command).dispatch(prompt="hi", model="low")
    assert result.status == "done"
    assert "GOOD-TEXT" in result.raw_output
    assert "MORE" in result.raw_output


@pytest.mark.parametrize("model", ["copilot:low", "copilot:high", "copilot:"])
def test_context_precheck_does_not_treat_a_tier_word_as_a_model(model: str) -> None:
    """Req327: Rondo holds no Copilot model names, so it has no context limit to check.

    The pre-check looked up the tier word ("low") as if it were a model, missed,
    and applied the default limit for unknown models. A prompt every other
    front door accepts was refused before the wrapper started.
    """
    from rondo.dispatch_routing import resolve_dispatch_engine

    plan = resolve_dispatch_engine(model=model, prompt="a" * 399_997)
    assert "context limit" not in str(plan.get("reason", ""))
    assert plan.get("engine") != "error", plan


def test_an_interrupt_kills_the_process_tree_too(tmp_path: Path, breaker: _FakeBreaker) -> None:
    """Req330: Ctrl+C during a run must not leave the wrapper's children running.

    The wrapper is started in its own session so one signal reaches its whole
    tree. The price is that the terminal's Ctrl+C no longer reaches it at all,
    so the adapter has to pass the stop on itself.
    """
    import signal
    import threading

    command, rec = _make_wrapper(tmp_path, 'sleep 60 &\necho $! > "$REC/grandchild"\nwait')
    timer = threading.Timer(1.0, os.kill, args=(os.getpid(), signal.SIGINT))
    timer.start()
    try:
        with pytest.raises(KeyboardInterrupt):
            CopilotAdapter(command=command).dispatch(prompt="hi", model="low", read_timeout=30)
    finally:
        timer.cancel()
    grandchild = int((rec / "grandchild").read_text(encoding="utf-8").strip())
    deadline = time.monotonic() + 5
    while _pid_alive(grandchild) and time.monotonic() < deadline:
        time.sleep(0.05)
    still_alive = _pid_alive(grandchild)
    if still_alive:
        os.kill(grandchild, 9)  # -- do not leave it behind when the test fails
    assert not still_alive


# -- sig: mgh-6201.cd.bd955f.af5d.f2fc0f
