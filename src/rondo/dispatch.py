# SPDX-FileCopyrightText: 2026 Mark Hubers
# SPDX-License-Identifier: MIT
"""Rondo dispatch — send tasks to Claude via `claude -p`.

Rondo-REQ-100 reqs 12-28, Rondo-STD-108, Rondo-IFS-100, Rondo-STD-110.
This is the L1 layer: uses engine types (L0) and config settings (L0).

Session 91 Sprint 19: Split into 3 modules (Cursor Finding #144):
    dispatch_prompt.py — prompt building + constants
    dispatch_parse.py — JSON extraction + error classification
    dispatch.py (this) — core subprocess dispatch + env + model

All functions re-exported here for backward compatibility.
"""

from __future__ import annotations

import json
import logging
import os
import re
import select
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path

from rondo._build import is_public_build as _is_public_build  # -- RONDO-332 P1-6 seam
from rondo.audit import AuditConfig, AuditRecord, AuditTrail
from rondo.config import RondoConfig
from rondo.dispatch_parse import (
    _collect_assistant_text,
    classify_error,
    detect_auth_loss,
    extract_modified_files,
    extract_structured_output,
    parse_stream_json_events,
    parse_task_json,
)
from rondo.dispatch_prompt import (
    RONDO_RESULT_SCHEMA,
    build_prompt,
)
from rondo.engine import DispatchUsage, ErrorPayload, Task, TaskResult, validate_task
from rondo.history import DispatchRecord, log_dispatch
from rondo.metrics import compute_metrics
from rondo.sanitize import sanitize_task_result
from rondo.spool import spool_result

logger = logging.getLogger(__name__)

# -- Maximum size for raw_output in result files (Rondo-STD-110 R2)
# -- RONDO-206 Finding #216: 1M context era — static 1MB cap was too small
# -- for sonnet[1m]/opus[1m]/gemini-2.5-pro responses. Now scales with the
# -- model's context window: allow up to 25% of the input token budget as
# -- output bytes (conservative: ~4 chars per token for ASCII).
_MAX_OUTPUT_BYTES = 1024 * 1024  # -- 1MB fallback for unknown models


def _max_output_bytes_for_model(model: str) -> int:
    """Return the output byte cap for a given model — RONDO-206 #216.

    Scales with MODEL_CONTEXT_LIMITS so 1M-context models can return
    proportionally larger responses. Formula: `limit_tokens * 2` bytes,
    floored at the 1MB static cap. The 2x factor reflects that LLM
    responses average ~2 chars per token (shorter than input which is
    ~4 chars/token) while leaving headroom for long-form outputs.

    Examples:
        sonnet (200K tokens)   → max(1MB, 400KB)  = 1MB   (static floor)
        sonnet[1m] (1M tokens) → max(1MB, 2MB)    = 2MB
        gemini-2.5-pro (2M)    → max(1MB, 4MB)    = 4MB
        unknown                → 1MB (static)
    """
    try:
        from rondo.config import MODEL_CONTEXT_LIMITS  # pylint: disable=import-outside-toplevel
    except ImportError:
        return _MAX_OUTPUT_BYTES

    # -- Strip provider prefix if present (e.g., "gemini:flash" → "flash")
    check_model = model.split(":", 1)[-1] if ":" in model else model
    limit_tokens = MODEL_CONTEXT_LIMITS.get(check_model)
    if limit_tokens is None:
        return _MAX_OUTPUT_BYTES
    # -- Scale output cap with context — 2 bytes per token, 1MB floor
    return max(_MAX_OUTPUT_BYTES, limit_tokens * 2)


# -- Rondo-REQ-100 req 071: CC version detection (cached per process)
_cc_version_cache: tuple[int, int, int] | None = None
_BARE_MIN_VERSION = (2, 1, 81)


def _attach_metrics(result: TaskResult, config: RondoConfig) -> None:
    """Attach metrics to result — ALWAYS-ON, every path.

    RONDO-388: MERGE, never replace — per-result flags set earlier in the
    pipeline (sanitize_failed, stream_reattempts) must survive; the wholesale
    `result.metrics = report.to_dict()` silently clobbered them.
    """
    try:
        report = compute_metrics(audit_dir=config.audit_dir)
        result.metrics = {**report.to_dict(), **result.metrics}
    except (ImportError, OSError, TypeError):
        pass


def _get_audit_trail(config: RondoConfig) -> AuditTrail | None:
    """Create AuditTrail if audit_dir is configured — STD-113."""
    if not config.audit_dir:
        return None
    try:
        return AuditTrail(config=AuditConfig(audit_dir=config.audit_dir))
    except (OSError, TypeError) as exc:
        logger.debug("Audit trail init failed (non-fatal): %s", exc)
        return None


def detect_cc_version(binary: str = "claude") -> tuple[int, int, int] | None:
    """Detect Claude Code version via `claude --version`.

    Returns (major, minor, patch) or None if unavailable.
    Caches result — called once per process lifetime.
    """
    global _cc_version_cache  # noqa: PLW0603  # pylint: disable=global-statement
    if _cc_version_cache is not None:
        return _cc_version_cache
    try:
        result = subprocess.run(
            [binary, "--version"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        if result.returncode == 0:
            version_str = result.stdout.strip().split()[0]
            parts = version_str.split(".")
            _cc_version_cache = (int(parts[0]), int(parts[1]), int(parts[2]))
            return _cc_version_cache
    except (FileNotFoundError, IndexError, ValueError, subprocess.TimeoutExpired):
        pass
    return None


# ──────────────────────────────────────────────────────────────────
#  Environment Preparation — Rondo-REQ-100 reqs 13, 17, 18
# ──────────────────────────────────────────────────────────────────


def prepare_env(config: RondoConfig) -> dict[str, str]:
    """Build child process environment.

    Always strips CLAUDECODE (req 13).
    Strips ANTHROPIC_API_KEY when auth=max (req 17).
    Keeps ANTHROPIC_API_KEY when auth=api (req 18).

    RONDO-332 (P1-6): defense in depth — even if config validation was
    bypassed, a public build refuses the Max-subscription pattern here.
    """
    if config.auth == "max" and _is_public_build():
        raise ValueError(
            "auth=max is not available in this distribution — use auth=api "
            "with an API key (e.g. ANTHROPIC_API_KEY env var)."
        )
    env = dict(os.environ)

    # -- Always strip CLAUDECODE (nested session guard)
    env.pop("CLAUDECODE", None)

    # -- Auth-based key handling
    if config.auth == "max":
        env.pop("ANTHROPIC_API_KEY", None)

    return env


# ──────────────────────────────────────────────────────────────────
#  Model Resolution — Rondo-REQ-100 reqs 20-23
# ──────────────────────────────────────────────────────────────────

VALID_MODELS: set[str] = {"opus", "sonnet", "haiku", "fable", "opus[1m]", "sonnet[1m]"}


def resolve_model(
    cli_model: str | None,
    task: Task,
    config: RondoConfig,
) -> str:
    """COALESCE: CLI → task.model → config.default_model.

    Rondo-REQ-100 req 21: CLI override → task hint → config default.
    Validates against VALID_MODELS — fails fast with clear message.
    """
    model = cli_model or task.model or config.default_model
    if model not in VALID_MODELS:
        raise ValueError(f"Invalid model '{model}' for task '{task.name}'. Valid: {sorted(VALID_MODELS)}")
    return model


# ──────────────────────────────────────────────────────────────────
#  Result Saving — Rondo-REQ-100 req 15, Rondo-STD-110 S5, R2
# ──────────────────────────────────────────────────────────────────


def save_result(
    result: TaskResult,
    usage: DispatchUsage,
    results_dir: str,
) -> str:
    """Save task result to JSON file with restrictive permissions.

    Rondo-STD-110 S5: file permissions 0o600.
    Rondo-STD-110 R2: raw_output truncated per-model (RONDO-206 #216).
    Rondo-STD-108 rule 8: no credentials in output (enforced by env prep).
    """
    out_dir = Path(results_dir)
    out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    # -- Build result dict
    data = asdict(result)

    # -- RONDO-206 #216: dynamic truncation cap based on model's context window.
    # -- 1M-context models (sonnet[1m], gemini-2.5-pro) get proportionally larger
    # -- output allowances; unknown models fall back to the 1MB static cap.
    max_output = _max_output_bytes_for_model(result.model or "")
    if len(data.get("raw_output", "")) > max_output:
        mb_label = f"{max_output // (1024 * 1024)}MB" if max_output >= 1024 * 1024 else f"{max_output}B"
        data["raw_output"] = (
            data["raw_output"][:max_output] + f"\n... [TRUNCATED — exceeded {mb_label} limit for model {result.model}]"
        )

    # -- Add usage data
    data["usage"] = asdict(usage)

    # -- Remove callable fields (not serializable)
    # -- TaskResult doesn't have callables, but safety check
    for key in list(data.keys()):
        if callable(data[key]):
            data[key] = str(data[key])

    # -- Write with restrictive permissions — RONDO-393 (8.3, STD-110 r012):
    # -- born 0o600 via mkstemp + atomic replace; the old write_text-then-chmod
    # -- left a window where the full payload sat at umask perms.
    safe_name = re.sub(r"[^\w\-.]", "_", result.task_name)
    filepath = out_dir / f"task-{safe_name}.json"
    fd, tmp_name = tempfile.mkstemp(dir=out_dir, prefix=f"task-{safe_name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(data, indent=2, default=str))
        os.replace(tmp_name, filepath)
    except OSError:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise

    return str(filepath)


# ──────────────────────────────────────────────────────────────────
#  Dispatch — Rondo-REQ-100 reqs 12-28, Rondo-STD-108, Rondo-STD-110
# ──────────────────────────────────────────────────────────────────


def dispatch_task(
    task: Task,
    config: RondoConfig,
    *,
    cli_model: str | None = None,
    round_name: str = "",
) -> tuple[TaskResult, DispatchUsage]:
    """Dispatch a single task. Returns (TaskResult, DispatchUsage).

    Handles three cases:
        1. dry_run — return prompt without invoking
        2. auto task — call task.auto_fn() directly
        3. interactive task — invoke claude -p subprocess

    RONDO-205 Finding #242: bind_request_id wraps the whole dispatch so
    log_event calls anywhere downstream (adapters, audit, providers)
    share the same request_id for correlation across the call chain.
    """
    # -- #242: import inside function to avoid circular import risk
    from contextlib import nullcontext  # pylint: disable=import-outside-toplevel

    from rondo.structured_log import (  # pylint: disable=import-outside-toplevel
        bind_request_id,
        get_request_id,
        log_event,
    )

    # -- Only bind if not already bound (caller may have already set one)
    already_bound = bool(get_request_id())
    ctx = bind_request_id() if not already_bound else nullcontext()
    with ctx:
        timestamp = datetime.now(UTC).isoformat()
        log_event(
            "INFO",
            "dispatch_task start",
            component="dispatch",
            task=task.name,
            auth=config.auth,
            round_name=round_name,
            is_auto=task.is_auto,
        )

        # -- Pre-dispatch validation (Rondo-STD-108 defensive check)
        task_errors = validate_task(task)
        if task_errors:
            msg = "; ".join(task_errors)
            logger.warning("Task '%s' failed validation: %s", task.name, msg)
            log_event(
                "ERROR",
                "dispatch_task validation failed",
                component="dispatch",
                task=task.name,
                validation_errors=task_errors,
            )
            result = TaskResult(
                task_name=task.name,
                status="error",
                error_code="ERR_INTERNAL",
                error_message=f"Validation failed: {msg}",
                raw_output="",
                model="",
                auth_mode=config.auth,
                timestamp=timestamp,
            )
            _attach_metrics(result, config)
            return result, DispatchUsage(task_name=task.name)

        model = resolve_model(cli_model, task, config)

        # -- Case 1: Dry run (Rondo-REQ-100 req 16)
        if config.dry_run:
            prompt = build_prompt(task) if not task.is_auto else f"[AUTO] {task.name}"
            log_event("INFO", "dispatch_task dry_run", component="dispatch", task=task.name, model=model)
            result = TaskResult(
                task_name=task.name,
                status="skipped",
                prompt_sent=prompt,
                raw_output="",
                model=model,
                auth_mode=config.auth,
                timestamp=timestamp,
            )
            _attach_metrics(result, config)
            return result, DispatchUsage(task_name=task.name, model=model)

        # -- Case 2: Auto task (Rondo-REQ-100 req 4)
        if task.is_auto:
            r, u = _dispatch_auto(task, config, model, timestamp)
            _attach_metrics(r, config)
            log_event(
                "INFO",
                "dispatch_task auto complete",
                component="dispatch",
                task=task.name,
                status=r.status,
                duration_sec=r.duration_sec,
            )
            return r, u

        # -- Case 3: Interactive task (Rondo-REQ-100 reqs 12-28)
        r, u = _dispatch_interactive(task, config, model, timestamp, round_name=round_name)
        log_event(
            "INFO",
            "dispatch_task interactive complete",
            component="dispatch",
            task=task.name,
            status=r.status,
            error_code=r.error_code,
            duration_sec=r.duration_sec,
            cost_usd=u.cost_usd,
        )
        return r, u


def _dispatch_auto(
    task: Task,
    config: RondoConfig,
    model: str,
    timestamp: str,
) -> tuple[TaskResult, DispatchUsage]:
    """Execute an auto task by calling its callable directly."""
    start = time.monotonic()
    try:
        if task.auto_fn is None:
            raise ValueError(f"Task '{task.name}' has no auto_fn")
        passed, detail = task.auto_fn()
        status = "done" if passed else "error"
        return (
            TaskResult(
                task_name=task.name,
                status=status,
                raw_output=detail,
                duration_sec=time.monotonic() - start,
                model=model,
                auth_mode=config.auth,
                timestamp=timestamp,
            ),
            DispatchUsage(task_name=task.name, model=model),
        )
    except (TypeError, ValueError, RuntimeError, OSError, KeyError, AttributeError) as exc:
        logger.warning("Auto task %s failed: %s", task.name, exc)
        return (
            TaskResult(
                task_name=task.name,
                status="error",
                error_code="ERR_INTERNAL",
                error_message=str(exc),
                raw_output="",
                duration_sec=time.monotonic() - start,
                model=model,
                auth_mode=config.auth,
                timestamp=timestamp,
            ),
            DispatchUsage(task_name=task.name, model=model),
        )


def _make_error_result(
    task_name: str,
    *,
    error_code: str,
    error_message: str,
    prompt: str,
    raw_output: str = "",
    stderr: str = "",
    exit_code: int | None = None,
    duration: float = 0.0,
    model: str = "",
    auth: str = "",
    timestamp: str = "",
) -> tuple[TaskResult, DispatchUsage]:
    """Build a standardized error TaskResult + empty DispatchUsage.

    Extracted to reduce cyclomatic complexity in _dispatch_interactive().
    Every error path returns the same shaped result.
    FIX-674: also populates error_payload with recovery guidance.
    """
    from rondo.dispatch_parse import get_error_recovery  # pylint: disable=import-outside-toplevel

    recovery, transient = get_error_recovery(error_code)
    payload = ErrorPayload(
        code=error_code,
        message=error_message,
        recovery=recovery,
        transient=transient,
        layer="dispatch",
        model=model,
    )
    return (
        TaskResult(
            task_name=task_name,
            status="error",
            error_code=error_code,
            error_message=error_message,
            error_payload=payload,
            prompt_sent=prompt,
            raw_output=raw_output,
            stderr=stderr,
            exit_code=exit_code,
            duration_sec=duration,
            model=model,
            auth_mode=auth,
            timestamp=timestamp,
        ),
        DispatchUsage(task_name=task_name, model=model),
    )


def _pre_dispatch_guards(
    task: Task,
    config: RondoConfig,
    model: str,
    timestamp: str,
) -> tuple[TaskResult, DispatchUsage] | None:
    """Run pre-dispatch safety checks. Return error result if blocked, else None.

    Extracted from _dispatch_interactive for cyclomatic complexity (STD-107).
    Covers:
      - RONDO-204 #235: circuit breaker fast-path for Claude subprocess
      - RONDO-143/#237: in-session subprocess footgun guard (both auth modes)
      - RONDO-205 #237: audit trail warning when bypass env var is active
    """
    from rondo.retry import get_circuit_breaker  # pylint: disable=import-outside-toplevel

    # -- #235: circuit breaker for Claude subprocess path
    breaker = get_circuit_breaker()
    if breaker.is_open("claude_cli"):
        logger.error("Claude subprocess circuit breaker OPEN — cooldown active")
        result = TaskResult(
            task_name=task.name,
            status="error",
            error_code="ERR_PROVIDER_DOWN",
            error_message="claude_cli circuit breaker OPEN — cooldown active",
            model=model,
            auth_mode=config.auth,
            timestamp=timestamp,
        )
        _attach_metrics(result, config)
        return result, DispatchUsage(task_name=task.name, model=model)

    # -- #237/#254: footgun guard — relaxed for non-bare subprocess dispatch.
    # -- RONDO-254: non-bare subprocess uses Max plan OAuth (free, works).
    # -- bare subprocess kills OAuth (needs API key, blocked unless overridden).
    # -- prepare_env always strips CLAUDECODE to prevent nested session guard.
    in_claude_code = bool(os.environ.get("CLAUDECODE"))
    is_claude_model = model in VALID_MODELS
    override_active = bool(os.environ.get("RONDO_ALLOW_IN_SESSION_SUBPROCESS"))
    use_bare = config.bare if (task is None or task.bare is None) else task.bare

    if in_claude_code and is_claude_model and use_bare and not override_active:
        auth_detail = "max plan" if config.auth == "max" else "API key"
        logger.error(
            "Subprocess footgun blocked: in-session Claude model '%s' routed to claude -p (%s). "
            "Use agent plan instead (v0.7 router).",
            model,
            auth_detail,
        )
        result = TaskResult(
            task_name=task.name,
            status="error",
            error_code="ERR_SUBPROCESS_FOOTGUN",
            error_message=(
                f"In-session subprocess dispatch blocked for Claude model '{model}' "
                f"(auth={config.auth}). This is a v0.7 safety guard — subprocess dispatch "
                f"from inside Claude Code causes cost surprise (auth=api) or 100% failure "
                f"(auth=max). Use empty model (inline) or different Claude model (agent). "
                f"Override with RONDO_ALLOW_IN_SESSION_SUBPROCESS=1."
            ),
            model=model,
            auth_mode=config.auth,
            timestamp=timestamp,
        )
        _attach_metrics(result, config)
        return result, DispatchUsage(task_name=task.name, model=model)

    # -- #237: audit trail when bypass env var is used
    if in_claude_code and is_claude_model and override_active:
        logger.warning(
            "FOOTGUN OVERRIDE ACTIVE: RONDO_ALLOW_IN_SESSION_SUBPROCESS=1 is bypassing "
            "the in-session subprocess guard for model '%s' (auth=%s, task=%s). "
            "This path has known failure modes — ensure intentional use.",
            model,
            config.auth,
            task.name,
        )

    return None  # -- No guard tripped — proceed with dispatch


def _dispatch_interactive(
    task: Task,
    config: RondoConfig,
    model: str,
    timestamp: str,
    round_name: str = "",
) -> tuple[TaskResult, DispatchUsage]:
    """Execute an interactive task via claude -p subprocess.

    Rondo-STD-110 S1: command as list, never shell=True.
    Rondo-STD-110 R1: SIGTERM-first kill sequence.
    Rondo-STD-108: all exceptions caught and converted to error results.

    Pre-dispatch safety checks live in _pre_dispatch_guards() for complexity.
    """
    # -- Pre-dispatch guards (circuit breaker + footgun). Returns error result
    # -- if a guard fires, None if dispatch should proceed.
    guard_result = _pre_dispatch_guards(task, config, model, timestamp)
    if guard_result is not None:
        return guard_result

    # -- #235: breaker was checked in _pre_dispatch_guards, now needed for success/failure
    from rondo.retry import get_circuit_breaker  # pylint: disable=import-outside-toplevel

    breaker = get_circuit_breaker()

    prompt = build_prompt(task)
    env = prepare_env(config)
    start = time.monotonic()
    cmd = _build_subprocess_cmd(config, prompt, model)

    # -- STD-113: record INTENT before dispatch (crash-safe)
    audit_trail = _get_audit_trail(config)
    audit_record = None
    if audit_trail:
        audit_record = audit_trail.record_intent(
            task_name=task.name,
            round_name=round_name,
            model=model,
            prompt=prompt,
            task_type=getattr(task, "task_type", "") or "",
        )

    try:
        stdout, stderr, returncode, timed_out = _run_subprocess(
            cmd,
            env,
            config.task_timeout_sec,
            cwd=config.project,
            watchdog_sec=config.watchdog_timeout_sec if not os.environ.get("RONDO_TEST_DIR") else 0,  # -- #191
            stdin_text=prompt,  # -- Finding #177: pipe via stdin, not CLI arg
        )
        duration = time.monotonic() - start

        # -- Handle timeout
        if timed_out:
            breaker.record_failure("claude_cli")  # -- #235
            result, usage = _make_error_result(
                task.name,
                error_code="ERR_TIMEOUT",
                error_message=f"Task timed out after {config.task_timeout_sec}s",
                prompt=prompt,
                raw_output=stdout,
                stderr=stderr,
                duration=duration,
                model=model,
                auth=config.auth,
                timestamp=timestamp,
            )
            return _finalize_dispatch(result, usage, config, audit_trail, audit_record, round_name=round_name)

        # -- Handle non-zero exit (Rondo-REQ-100 req 27)
        # -- RONDO-259: non-zero exit with valid assistant output = hook failure,
        # -- not dispatch failure. Parse the response instead of returning error.
        # -- DELIBERATE TRADE-OFF (re-flagged by cursor-review RONDO-358, kept):
        # -- Claude Code exits non-zero when a POST-DISPATCH HOOK fails even
        # -- though the model answered correctly — the common case here (Caliber
        # -- hooks). Treating that as failure would falsely fail good dispatches.
        # -- Residual risk (rare): a process that crashed AFTER emitting partial
        # -- text is recorded done. We accept it because (a) the output is real
        # -- and preserved, (b) the non-zero exit is logged below (not silent),
        # -- and (c) hook-failure >> mid-stream-crash in this deployment. If a
        # -- crash-masking case is ever observed, gate on a stream-completion
        # -- marker rather than flipping the whole branch to failure.
        if returncode != 0:
            assistant_text = _collect_assistant_text(
                parse_stream_json_events(stdout.split("\n"), task_name=task.name)[0]
            )
            if assistant_text.strip():
                # -- AI responded despite hook failure — parse normally
                logger.warning("Non-zero exit (%d) but assistant responded — parsing output", returncode)
                return _parse_and_build_result(
                    task,
                    config,
                    model,
                    timestamp,
                    prompt,
                    stdout,
                    "",
                    returncode,
                    duration,
                    audit_trail=audit_trail,
                    audit_record=audit_record,
                    round_name=round_name,
                )
            breaker.record_failure("claude_cli")  # -- #235
            result, usage = _make_error_result(
                task.name,
                error_code=classify_error(stderr),
                error_message=stderr[:500] if stderr else "Non-zero exit code",
                prompt=prompt,
                raw_output=stdout,
                stderr=stderr,
                exit_code=returncode,
                duration=duration,
                model=model,
                auth=config.auth,
                timestamp=timestamp,
            )
            return _finalize_dispatch(result, usage, config, audit_trail, audit_record, round_name=round_name)

        # -- Handle empty stdout (Rondo-STD-108: ERR_EMPTY_OUTPUT)
        if not stdout or not stdout.strip():
            breaker.record_failure("claude_cli")  # -- #235
            result, usage = _make_error_result(
                task.name,
                error_code="ERR_EMPTY_OUTPUT",
                error_message="Empty stdout — possible auth failure",
                prompt=prompt,
                stderr=stderr,
                exit_code=returncode,
                duration=duration,
                model=model,
                auth=config.auth,
                timestamp=timestamp,
            )
            return _finalize_dispatch(result, usage, config, audit_trail, audit_record, round_name=round_name)

        # -- RONDO-204 #235: success path — record breaker success
        breaker.record_success("claude_cli")

        # -- Parse and build success result
        return _parse_and_build_result(
            task,
            config,
            model,
            timestamp,
            prompt,
            stdout,
            stderr,
            returncode,
            duration,
            audit_trail=audit_trail,
            audit_record=audit_record,
            round_name=round_name,
        )

    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        # -- Rondo-STD-108 rule 9: subprocess + I/O failures caught
        breaker.record_failure("claude_cli")  # -- #235
        logger.warning("Interactive dispatch failed for task %s: %s", task.name, exc)
        result, usage = _make_error_result(
            task.name,
            error_code="ERR_INTERNAL",
            error_message=str(exc),
            prompt=prompt,
            duration=time.monotonic() - start,
            model=model,
            auth=config.auth,
            timestamp=timestamp,
        )
        return _finalize_dispatch(result, usage, config, audit_trail, audit_record, round_name=round_name)


def finalize_dispatch(
    result: TaskResult,
    usage: DispatchUsage,
    config: RondoConfig,
    audit_trail: AuditTrail | None,
    audit_record: AuditRecord | None,
    round_name: str = "",
) -> tuple[TaskResult, DispatchUsage]:
    """Public accessor for shared ALWAYS-ON pipeline (RONDO-139).

    Both success and error paths in dispatch routing call this to ensure
    audit/sanitize/spool/history/metrics run for every result.
    """
    return _finalize_dispatch(result, usage, config, audit_trail, audit_record, round_name=round_name)


def _rate_json_response(result: TaskResult) -> tuple[bool | None, bool | None]:
    """REQ-111 reqs 440-441: auto-rate JSON response quality.

    Extracted from _finalize_dispatch (RONDO-322 complexity lock).
    """
    if not (result.raw_output and result.status == "done"):
        return None, None
    try:
        from rondo.smart_return import validate_return_json  # pylint: disable=import-outside-toplevel

        rating = validate_return_json(result.raw_output)
        return rating.get("_json_valid"), rating.get("_fields_complete")
    except (ImportError, TypeError, ValueError):
        return None, None  # -- smart_return not available or response not ratable


def _write_audit_outcome(
    result: TaskResult,
    usage: DispatchUsage,
    audit_trail: AuditTrail,
    audit_record: AuditRecord,
    round_name: str,
) -> None:
    """STD-113 OUTCOME write with forensics — extracted from _finalize_dispatch.

    Best-effort: an audit write failure never breaks the dispatch result.
    """
    json_valid, fields_complete = _rate_json_response(result)
    try:
        audit_trail.record_outcome(
            dispatch_id=audit_record.dispatch_id,
            task_name=result.task_name,
            round_name=round_name,
            model=result.model,
            status=result.status,
            exit_code=result.exit_code or 0,
            error_code=result.error_code,
            cost_usd=usage.cost_usd,
            duration_sec=result.duration_sec,
            raw_output=result.raw_output,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            files_modified=result.files_modified,
            json_valid=json_valid,
            fields_complete=fields_complete,
            # -- STD-113 reqs 021-026 (RONDO-301): forensics — failures
            # -- carry their own explanation into the audit trail.
            error_message=result.error_message or "",
            stderr=result.stderr or "",
            blocked_reason=((result.parsed_result or {}).get("question", "") if result.status == "blocked" else ""),
        )
    except (OSError, TypeError) as exc:
        logger.debug("Audit outcome failed (non-fatal): %s", exc)


_QUARANTINE_STUB = "[QUARANTINED: sanitize failed — see quarantine store]"


def _quarantine_scrub_failure(result: TaskResult, exc: Exception) -> None:
    """RONDO-391 (ROAD-TO-8 8.1): quarantine an unscrubbed result, redact in place.

    STD-114 r006 (MUST scrub before persisting) vs the golden rule (never lose
    data): quarantine satisfies both. The raw payload goes to a locked-down
    store (mkstemp → file born 0o600; <RONDO_TEST_DIR>/quarantine/ in tests,
    ~/.rondo/quarantine/ in prod), then the in-flight result is REDACTED in
    place so audit OUTCOME, spool, result files, and history only ever see the
    stub. If the quarantine write itself fails, redaction still happens —
    dropping one result's text beats persisting secrets — logged at ERROR.
    """
    error_detail = f"{type(exc).__name__}: {exc}"
    qpath = ""
    try:
        test_dir = os.environ.get("RONDO_TEST_DIR")
        qdir = os.path.join(test_dir, "quarantine") if test_dir else os.path.expanduser("~/.rondo/quarantine")
        os.makedirs(qdir, mode=0o700, exist_ok=True)
        fd, qpath = tempfile.mkstemp(dir=qdir, prefix="quarantine-", suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"sanitize_error": error_detail, "result": asdict(result)}, fh, indent=2, default=str)
    except Exception as write_exc:  # noqa: BLE001  -- redaction below MUST run (mid-point review #2)
        # -- The same RecursionError that defeated sanitize would recurse again
        # -- in asdict/json.dump here — (OSError, TypeError, ValueError) let it
        # -- escape BEFORE redaction, leaving the result raw. Any write failure
        # -- drops the payload; redaction wins over retention.
        logger.error(
            "-ERROR- quarantine write FAILED for '%s' (%s: %s) — unscrubbed payload DROPPED from all stores (redaction wins over retention)",
            result.task_name,
            type(write_exc).__name__,
            write_exc,
        )
        qpath = ""
    # -- Redact EVERY field sanitize_task_result scrubs (mid-point review #1:
    # -- prompt_sent was left raw — a secret in the prompt reached spool/
    # -- history/envelope on the fail path, re-opening the STD-104 r023 hole).
    result.raw_output = _QUARANTINE_STUB
    result.parsed_result = None
    result.stderr = ""
    result.prompt_sent = _QUARANTINE_STUB
    result.metrics["sanitize_failed"] = True
    result.context_data["sanitize_error"] = error_detail
    result.context_data["quarantine_file"] = qpath
    logger.warning(
        "-WARNING- sanitize FAILED for '%s' (%s) — raw result QUARANTINED to %s and WITHHELD from audit/spool/history",
        result.task_name,
        error_detail,
        qpath or "[quarantine write failed — payload dropped]",
    )


def _finalize_dispatch(
    result: TaskResult,
    usage: DispatchUsage,
    config: RondoConfig,
    audit_trail: AuditTrail | None,
    audit_record: AuditRecord | None,
    round_name: str = "",
) -> tuple[TaskResult, DispatchUsage]:
    """Shared ALWAYS-ON pipeline for ALL dispatch paths (success + error).

    Cursor review (Session 92): error paths were skipping audit OUTCOME,
    sanitize, spool, and history. This function runs on every path.

    RONDO-140 (Finding #204): SANITIZE BEFORE AUDIT. Secrets in raw_output
    must be scrubbed before audit_trail.record_outcome writes to JSONL.
    Order: dispatch_id → SANITIZE → audit OUTCOME → spool → metrics → history.
    """
    # -- STD-113: set dispatch_id on result
    if audit_record:
        result.dispatch_id = getattr(audit_record, "dispatch_id", "")

    # -- STD-114: SANITIZE FIRST — before any persistence (RONDO-140 / Finding #204)
    try:
        result, _sr = sanitize_task_result(result, config=None)
    except Exception as exc:  # noqa: BLE001  -- STD-114 r006 boundary, see helper
        # -- RONDO-391 (ROAD-TO-8 8.1, amending the RONDO-388 ruling): ANY scrub
        # -- failure (incl. RecursionError/re.error the old narrow except missed)
        # -- QUARANTINES the raw payload — never-lose-data preserved in a
        # -- locked-down store, while audit/result/spool/history get a stub.
        _quarantine_scrub_failure(result, exc)

    # -- STD-113: record audit OUTCOME (sanitized raw_output + auto-rating)
    if audit_trail and audit_record:
        _write_audit_outcome(result, usage, audit_trail, audit_record, round_name)

    # -- REQ-101 req 045: spool only for async/overnight callers
    if config.spool_enabled:
        try:
            test_dir = os.environ.get("RONDO_TEST_DIR")
            _spool_dir = os.path.join(test_dir, "spool") if test_dir else os.path.expanduser("~/.rondo/spool")
            spool_result(
                task_name=result.task_name,
                result=asdict(result),
                spool_dir=_spool_dir,
            )
        except (OSError, TypeError) as exc:
            logger.debug("Spool write failed (non-fatal): %s", exc)

    # -- ALWAYS-ON: embed metrics in every result (no second call)
    _attach_metrics(result, config)

    # -- REQ-104: log to history
    _log_to_history(result, usage, config)

    return result, usage


def _build_subprocess_cmd(
    config: RondoConfig,
    _prompt: str,
    model: str,
    *,
    task: Task | None = None,
) -> list[str]:
    """Build the claude -p command as a list (Rondo-STD-110 S1: never shell=True).

    REQ-100 reqs 022-024: tool_mode controls --tools/--dangerously-skip-permissions.
    REQ-100 reqs 047-049: --permission-mode from config.
    REQ-100 reqs 071-073: --bare for automated dispatch.
    """
    # -- Finding #177: prompt piped via stdin, not CLI arg (ARG_MAX safe)
    cmd = [
        config.claude_binary,
        "-p",
        "--model",
        model,
        "--output-format",
        config.output_format,
    ]
    if config.effort:
        cmd.extend(["--effort", config.effort])
    if config.permission_mode:
        cmd.extend(["--permission-mode", config.permission_mode])

    # -- Rondo-REQ-100 req 071-073: --bare for automated dispatch
    # -- Task can opt out with bare=False (req 073: Caliber enforcement needed)
    # -- Only add --bare when CC version >= 2.1.81 (req 071)
    use_bare = config.bare
    if task and task.bare is not None:
        use_bare = task.bare
    if use_bare and config.auth == "max":
        # -- IFS-100 req 015 (RONDO-301, Finding #293): --bare disables OAuth/
        # -- keychain auth, and auth=max strips ANTHROPIC_API_KEY from the child
        # -- env — the combination is a deterministic "Not logged in" (the TRUE
        # -- root cause of the historic 13.3% auth-failure bucket, 33 records).
        # -- Dual-Path-With-Alerting: run NON-bare on Max (works, free) + warn.
        logger.warning(
            "-WARNING- --bare requires ANTHROPIC_API_KEY but auth=max strips it. "
            "Running NON-bare on Max auth (hooks active). Use auth=api for --bare."
        )
        use_bare = False
    if use_bare:
        cc_ver = _cc_version_cache or detect_cc_version(config.claude_binary)
        if cc_ver and cc_ver >= _BARE_MIN_VERSION:
            cmd.append("--bare")
        else:
            logger.info("--bare skipped: CC version %s < %s", cc_ver, _BARE_MIN_VERSION)

    # -- RONDO-257/264: claude_p_* flags extracted for complexity budget
    _add_claude_p_flags(cmd, config)

    # -- REQ-100 reqs 022-024: tool_mode controls tool access (legacy, pre-RONDO-257)
    if task:
        if task.tool_mode == "none":
            cmd.extend(["--tools", ""])
        elif task.tool_mode == "sandbox":
            cmd.append("--dangerously-skip-permissions")
        # -- "default" adds no flags

    # -- REQ-100 reqs 078-081: cost, output, session control
    _add_output_flags(cmd, config)

    return cmd


def _add_claude_p_flags(cmd: list[str], config: RondoConfig) -> None:
    """Add claude_p_* flags from config.toml (RONDO-257, REQ-111 reqs 470-474).

    Handles: --system-prompt, --allowedTools, --max-turns, --add-dir, --json-schema.
    COALESCE: claude_p_rules → dispatch_system_prompt (legacy).
    """
    rules = config.claude_p_rules or config.dispatch_system_prompt
    if rules:
        cmd.extend(["--system-prompt", rules])
    if config.claude_p_allowed_tools:
        cmd.extend(["--allowedTools", config.claude_p_allowed_tools])
    if config.claude_p_max_turns > 0:
        cmd.extend(["--max-turns", str(config.claude_p_max_turns)])
    if config.claude_p_add_dir:
        cmd.extend(["--add-dir", config.claude_p_add_dir])
    # -- RONDO-261: single --json-schema — claude_p_json_schema first, else legacy json_schema ("auto" → canonical)
    schema_for_cli = config.claude_p_json_schema
    if not schema_for_cli:
        schema_for_cli = RONDO_RESULT_SCHEMA if config.json_schema == "auto" else config.json_schema
    if schema_for_cli:
        cmd.extend(["--json-schema", schema_for_cli])


def _add_output_flags(cmd: list[str], config: RondoConfig) -> None:
    """Add cost/output/session flags — extracted for complexity (Rondo-REQ-100 reqs 078-081)."""
    if config.max_budget_usd is not None:
        cmd.extend(["--max-budget-usd", str(config.max_budget_usd)])
    # -- RONDO-261: --json-schema only in _build_subprocess_cmd (claude_p_* + legacy json_schema) — no duplicate here.
    # -- RONDO-261: system-prompt now handled by claude_p_rules in _build_subprocess_cmd.
    # -- Legacy dispatch_system_prompt "auto" path removed to prevent duplicate --system-prompt flag.
    # -- req 081: don't clutter CC session store
    cmd.append("--no-session-persistence")


def _run_with_watchdog(
    proc: subprocess.Popen,
    watchdog_sec: int,
    timed_out: threading.Event,
    kill_fn: Callable[[str], None],
    timer: threading.Timer,
) -> tuple[str, str, int, bool]:
    """Watchdog path: monitor stdout for silence, kill if idle.

    Caller (_run_subprocess) always opens stdout=PIPE; the None-guard is
    defensive (RONDO-338 mypy honesty pass) and mirrors a dead pipe.
    """
    stdout_parts: list[str] = []
    stderr_parts: list[str] = []
    stdout_pipe = proc.stdout
    if stdout_pipe is None:
        timer.cancel()
        proc.wait()
        return "", "", proc.returncode if proc.returncode is not None else -1, timed_out.is_set()

    try:
        while proc.poll() is None and not timed_out.is_set():
            ready, _, _ = select.select([stdout_pipe], [], [], watchdog_sec)
            if ready:
                chunk = stdout_pipe.readline()
                if chunk:
                    stdout_parts.append(chunk)
                else:
                    break
            else:
                kill_fn("watchdog_silence")
                break
        remaining = stdout_pipe.read()
        if remaining:
            stdout_parts.append(remaining)
        stderr_out = proc.stderr.read() if proc.stderr else ""
        if stderr_out:
            stderr_parts.append(stderr_out)
        proc.wait()
    finally:
        timer.cancel()

    rc = proc.returncode if proc.returncode is not None else -1
    return "".join(stdout_parts), "".join(stderr_parts), rc, timed_out.is_set()


def _run_subprocess(
    cmd: list[str],
    env: dict[str, str],
    timeout_sec: int,
    cwd: str = "",
    watchdog_sec: int = 0,
    stdin_text: str = "",
) -> tuple[str, str, int, bool]:
    """Launch subprocess with SIGTERM-first kill + watchdog silence detection.

    Returns (stdout, stderr, returncode, timed_out).
    Rondo-STD-110 R1: Popen for SIGTERM-first kill sequence.
    REQ-101 req 019-020: watchdog kills on output silence.
    Finding #177: prompt piped via stdin (ARG_MAX safe).
    """
    proc = subprocess.Popen(  # pylint: disable=consider-using-with
        cmd,
        stdin=subprocess.PIPE if stdin_text else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        cwd=cwd or None,
    )
    # -- Write prompt to stdin if provided
    if stdin_text and proc.stdin:
        proc.stdin.write(stdin_text)
        proc.stdin.close()

    timed_out = threading.Event()

    def _kill(reason: str) -> None:
        timed_out.set()
        logger.info("Killing subprocess: %s", reason)
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()

    # -- Hard timeout timer (always active)
    timer = threading.Timer(timeout_sec, lambda: _kill("task_timeout"))
    timer.start()

    # -- REQ-101 req 019-020: watchdog for output silence

    if watchdog_sec > 0 and sys.platform != "win32":
        try:
            return _run_with_watchdog(proc, watchdog_sec, timed_out, _kill, timer)
        finally:
            timer.cancel()

    # -- Simple mode (no watchdog)
    try:
        stdout, stderr = proc.communicate()
    finally:
        timer.cancel()

    return stdout or "", stderr or "", proc.returncode, timed_out.is_set()


def _parse_and_build_result(
    task: Task,
    config: RondoConfig,
    model: str,
    timestamp: str,
    prompt: str,
    stdout: str,
    stderr: str,
    returncode: int,
    duration: float,
    *,
    audit_trail: AuditTrail | None = None,
    audit_record: AuditRecord | None = None,
    round_name: str = "",
) -> tuple[TaskResult, DispatchUsage]:
    """Parse stream-json output and build success/partial TaskResult.

    Extracted from _dispatch_interactive() for complexity reduction.
    STD-113: records audit outcome. STD-114: sanitizes stored result.
    """
    events, usage = parse_stream_json_events(stdout.split("\n"), task_name=task.name)
    # -- RONDO-382 (checklist 13): dataclasses.replace beats the field-by-field
    # -- rebuild that drifted between here and dispatch_parse (R0801 pair).
    usage = replace(usage, task_name=task.name, model=model)

    # -- Rondo-REQ-100 req 079: prefer StructuredOutput over text JSON parsing
    assistant_text = _collect_assistant_text(events)

    # -- IFS-100 reqs 011/014 (RONDO-299): auth-loss is an AUTH failure, never
    # -- "partial". Structured check BEFORE the JSON fallback — 33 historic
    # -- "Not logged in" outputs were misfiled ERR_MALFORMED_JSON, and runs
    # -- kept dispatching on dead sessions.
    auth_signal = detect_auth_loss(assistant_text, stderr)
    if auth_signal:
        task_status = "error"
        error_code: str | None = "ERR_AUTH"
        error_message: str | None = f"session auth lost: detected {auth_signal!r} in subprocess output"
        parsed = None
    else:
        error_message = None
        parsed = extract_structured_output(events)
        if parsed is None:
            parsed = parse_task_json(assistant_text)
        if parsed is not None:
            task_status = parsed.get("status", "done")
            if task_status not in ("done", "blocked"):
                task_status = "done"
            error_code = None
        else:
            task_status = "partial"
            error_code = "ERR_MALFORMED_JSON"

    result = TaskResult(
        task_name=task.name,
        status=task_status,
        error_code=error_code,
        error_message=error_message,
        prompt_sent=prompt,
        raw_output=assistant_text,
        parsed_result=parsed,
        stderr=stderr,
        exit_code=returncode,
        duration_sec=duration,
        model=model,
        auth_mode=config.auth,
        timestamp=timestamp,
        cost_usd=usage.cost_usd,
        files_modified=extract_modified_files(assistant_text),
    )

    # -- ALWAYS-ON: shared finalizer for all paths (Cursor Session 92 review)
    return _finalize_dispatch(result, usage, config, audit_trail, audit_record, round_name=round_name)


def _log_to_history(
    result: TaskResult,
    usage: DispatchUsage,
    config: RondoConfig,
) -> None:
    """Log dispatch result to JSONL history — Rondo-REQ-104 req 001."""
    try:
        record = DispatchRecord(
            round_name="",  # -- set by caller if available
            task_name=result.task_name,
            model=result.model,
            status=result.status,
            cost_usd=usage.cost_usd,
            duration_sec=result.duration_sec,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            confidence=0.0,  # -- set from parsed JSON if available
            error_code=result.error_code or "",  # -- DispatchRecord wants str, TaskResult allows None
            budget_exceeded=usage.budget_exceeded,
        )
        history_dir = str(Path(config.results_dir).parent / "history")
        log_dispatch(record, history_dir)
    except (ImportError, OSError, TypeError) as exc:
        logger.debug("History logging failed (non-fatal): %s", exc)


# -- sig: mgh-6201.cd.bd955f.e969.492e19
