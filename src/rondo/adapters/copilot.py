# SPDX-FileCopyrightText: 2026 Mark Hubers
# SPDX-License-Identifier: MIT
"""Copilot adapter — GitHub Copilot as a CLI provider. REQ-109 reqs 326-334.

Every other adapter is an HTTP call paid by an API key. This one runs a
command-line wrapper as a subprocess, holds no key, and the seat behind it is
usually paid by an employer rather than by the person running Rondo.

What it does, per dispatch (one subprocess, never retried — req 330):

    <command> --quiet --file <prompt file> -C <empty dir> --tier <t> | --model <m>

The wrapper, default `copilot-ask`, must accept exactly those flags and print
the model's answer on stdout. It owns three things Rondo deliberately does not:

  - THE MODEL LIST. `copilot:high` goes to the wrapper as `--tier high`; Rondo
    never resolves a Copilot model name from its own config (req 327). One
    list of model names goes stale. Two disagree.
  - THE READ-ONLY GUARD. The wrapper denies the write tool. This adapter adds
    no flag that would lift that (req 329).
  - THE SAVED REPORT of every run.

Health strategy (req 073, req 333): healthy means the wrapper command resolves
on PATH. No model is called, because a health check that spends a request
from a metered seat is not a health check. Down means the command is missing.

Cost (req 332): `cost_usd` is 0.0. That means "no charge Rondo can see", not
"free". The seat has its own request quota and Rondo does not track it.

Import direction: copilot.py → engine, provider_base, retry, adapters.timeouts,
and config (lazy, only to read the wrapper command).
"""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import signal
import subprocess  # nosec B404 -- fixed argv, shell=False; the wrapper path comes from local config
import tempfile
import time
from pathlib import Path
from typing import Any

from rondo.adapters.timeouts import resolve_read_timeout
from rondo.engine import (
    ERR_EMPTY_RESPONSE,
    ERR_PROVIDER_DOWN,
    ERR_SUBPROCESS,
    ERR_TIMEOUT,
    TaskResult,
)
from rondo.provider_base import ProviderAdapter
from rondo.retry import get_circuit_breaker

logger = logging.getLogger(__name__)

PROVIDER = "copilot"
DEFAULT_COMMAND = "copilot-ask"

# -- req 327: Rondo's three tier words → the wrapper's --tier words. Rondo says
# -- "default" where the wrapper says "mid"; a blank model is the default tier.
_TIER_TO_WRAPPER: dict[str, str] = {"high": "high", "default": "mid", "low": "low", "": "mid"}

# -- How much of a failed run's output goes into error_message. The full text
# -- stays in raw_output; this is only the part a person reads first.
_ERROR_TAIL_CHARS = 600

# -- After SIGTERM, how long the process group gets before SIGKILL.
_KILL_GRACE_SEC = 3.0


def _tail(text: str) -> str:
    """Last few hundred characters of a run's output, for an error message."""
    stripped = text.strip()
    return stripped if len(stripped) <= _ERROR_TAIL_CHARS else "..." + stripped[-_ERROR_TAIL_CHARS:]


def _kill_process_group(proc: subprocess.Popen[str]) -> None:
    """Stop the wrapper AND whatever it started — req 330.

    The wrapper is a shell script whose child is the copilot binary. Killing
    only the shell leaves copilot running, spending quota on an answer nobody
    will read. The child was started in its own session, so its pid is also
    its process-group id and one signal reaches the whole tree.

    SIGKILL is ALWAYS sent after the grace period, even when the wrapper has
    already exited. The wrapper going away on SIGTERM says nothing about its
    children: one that ignores SIGTERM lived on, and held the output pipes
    open so the partial output was lost too (found by cross-model review,
    2026-12-03). A group with nobody left in it raises ProcessLookupError,
    which is the normal case and is ignored.
    """
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGTERM)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=_KILL_GRACE_SEC)
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=_KILL_GRACE_SEC)


class CopilotAdapter(ProviderAdapter):
    """Dispatches a prompt to GitHub Copilot through a local wrapper command."""

    name: str = PROVIDER

    def __init__(self, command: str = "") -> None:
        self.command = command or DEFAULT_COMMAND

    def time_limit_sec(self, **kwargs: Any) -> int:
        """Seconds one run may take — req 331, the req 212 COALESCE chain.

        Per-dispatch `read_timeout` → config `[timeouts]` → built-in. Treated
        as a thinking model at high effort: a Copilot run is an agent loop and
        minutes are normal.
        """
        return resolve_read_timeout(
            thinking=True,
            effort=str(kwargs.get("effort", "high")),
            per_dispatch=kwargs.get("read_timeout"),
        )

    def _selector_args(self, model: str) -> list[str]:
        """`--tier T` for a tier word or blank, `--model NAME` otherwise — req 327."""
        if model in _TIER_TO_WRAPPER:
            return ["--tier", _TIER_TO_WRAPPER[model]]
        return ["--model", model]

    def _error(self, task_name: str, model: str, code: str, message: str, start: float, **extra: Any) -> TaskResult:
        """Build an error TaskResult and count it against the breaker."""
        get_circuit_breaker().record_failure(PROVIDER)
        return TaskResult(
            task_name=task_name,
            status="error",
            error_code=code,
            error_message=message,
            model=model,
            duration_sec=time.monotonic() - start,
            auth_mode="cli",
            **extra,
        )

    def _run(self, argv: list[str], workdir: Path, limit: int) -> tuple[int | None, str, str]:
        """Run the wrapper once. Returns (exit code or None on timeout, stdout, stderr).

        stdin is closed: the Copilot CLI blocks forever on an open one, even in
        its non-interactive mode (req 329). `env` is not passed, so the child
        inherits this process's environment exactly as it is.
        """
        proc = subprocess.Popen(  # nosec B603 -- argv list, no shell; command is from local config
            argv,
            cwd=str(workdir),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            # -- Stated, not left to the locale. A byte that is not UTF-8
            # -- becomes a replacement mark; left to raise, one bad byte threw
            # -- away the whole answer.
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
        )
        try:
            out, err = proc.communicate(timeout=limit)
            return proc.returncode, out or "", err or ""
        except subprocess.TimeoutExpired:
            _kill_process_group(proc)
            # -- collect whatever it wrote before it was stopped; partial output is kept
            try:
                out, err = proc.communicate(timeout=_KILL_GRACE_SEC)
            except subprocess.TimeoutExpired:
                out, err = "", ""
            return None, out or "", err or ""
        except BaseException:
            # -- Ctrl+C, or anything else that ends this call early. The child
            # -- is in its own session, so the terminal's Ctrl+C never reaches
            # -- it: left alone it would run on, spending a request nobody is
            # -- waiting for. Stop it, then let the interrupt carry on up.
            _kill_process_group(proc)
            raise

    def dispatch(self, prompt: str, model: str, **kwargs: Any) -> TaskResult:
        """Send one prompt to Copilot through the wrapper, return a TaskResult.

        Prompt in, text out. The run happens in a new empty directory and the
        prompt is handed over as a file (req 328), so the reviewer sees nothing
        of the caller's working directory and the prompt never appears on a
        command line Rondo built.
        """
        # -- req 327: the dispatch front doors fall back to the WHOLE routing
        # -- string when the part after the colon is blank, so "copilot:" can
        # -- arrive here unsplit. Without this it went out as `--model copilot:`.
        if model.startswith(f"{PROVIDER}:"):
            model = model[len(PROVIDER) + 1 :].strip()
        shown_model = model or "default"
        task_name = kwargs.get("task_name", f"copilot-{shown_model}")
        start = time.monotonic()

        if get_circuit_breaker().is_open(PROVIDER):
            return TaskResult(
                task_name=task_name,
                status="error",
                error_code=ERR_PROVIDER_DOWN,
                error_message=f"{PROVIDER} circuit breaker OPEN — cooldown active",
                model=shown_model,
                duration_sec=0.0,
                auth_mode="cli",
            )

        executable = shutil.which(self.command)
        if executable is None:
            return self._error(
                task_name,
                shown_model,
                ERR_PROVIDER_DOWN,
                f"Copilot wrapper not found on PATH: {self.command}",
                start,
            )

        limit = self.time_limit_sec(**kwargs)
        with tempfile.TemporaryDirectory(prefix="rondo-copilot-") as scratch:
            workdir = Path(scratch) / "work"
            workdir.mkdir()
            prompt_file = Path(scratch) / "prompt.txt"
            prompt_file.write_text(prompt, encoding="utf-8")
            argv = [executable, "--quiet", "--file", str(prompt_file), "-C", str(workdir), *self._selector_args(model)]
            try:
                exit_code, out, err = self._run(argv, workdir, limit)
            except OSError as exc:
                return self._error(
                    task_name, shown_model, ERR_PROVIDER_DOWN, f"Copilot wrapper could not start: {exc}", start
                )

        return self._to_result(task_name, shown_model, argv, exit_code, out, err, start, limit)

    def _to_result(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        task_name: str,
        model: str,
        argv: list[str],
        exit_code: int | None,
        out: str,
        err: str,
        start: float,
        limit: int,
    ) -> TaskResult:
        """Map one finished (or stopped) run to a TaskResult — req 330, req 332."""
        text = out.strip()
        kept: dict[str, Any] = {"raw_output": text, "stderr": err.strip(), "command_sent": argv}

        if exit_code is None:
            return self._error(
                task_name,
                model,
                ERR_TIMEOUT,
                f"Copilot run stopped after the {limit}s time limit. Not retried (it would repeat a long run).",
                start,
                **kept,
            )
        if exit_code != 0:
            detail = _tail(out) or _tail(err) or "no output"
            return self._error(
                task_name,
                model,
                ERR_SUBPROCESS,
                f"Copilot wrapper exited {exit_code}: {detail}",
                start,
                exit_code=exit_code,
                **kept,
            )
        if not text:
            return self._error(
                task_name,
                model,
                ERR_EMPTY_RESPONSE,
                "Copilot wrapper exited 0 but printed no answer",
                start,
                exit_code=exit_code,
                **kept,
            )

        get_circuit_breaker().record_success(PROVIDER)
        return TaskResult(
            task_name=task_name,
            status="done",
            model=model,
            duration_sec=time.monotonic() - start,
            auth_mode="cli",
            cost_usd=0.0,
            exit_code=exit_code,
            **kept,
        )

    def health(self) -> bool:
        """True when the wrapper command resolves on PATH. Calls no model — req 333."""
        return shutil.which(self.command) is not None

    def models(self) -> list[str]:
        """The three tier words. The wrapper owns the real model names — req 327."""
        return ["high", "default", "low"]


def build_copilot_adapter() -> CopilotAdapter:
    """Build a CopilotAdapter from `[providers.copilot] command` — req 326.

    The one construction point, used by both the factory and provider routing.
    A missing or unreadable config, or a blank or non-text `command`, means
    the default wrapper. It never raises: a config problem must not turn a
    dispatch into a crash.
    """
    command = ""
    try:
        from rondo.config import get_rondo_config  # pylint: disable=import-outside-toplevel

        section = get_rondo_config().get("providers", {}).get(PROVIDER, {})
        if isinstance(section, dict):
            configured = section.get("command", "")
            command = configured.strip() if isinstance(configured, str) else ""
    except (OSError, TypeError, ValueError, KeyError, AttributeError) as exc:
        logger.warning("Could not read [providers.copilot] from config: %s — using %s", exc, DEFAULT_COMMAND)
    return CopilotAdapter(command=command)
