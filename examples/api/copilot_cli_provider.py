# SPDX-FileCopyrightText: 2026 Mark Hubers
# SPDX-License-Identifier: MIT
# rondo-meta: mode=subprocess provider=copilot category=review value="Second opinion from GitHub Copilot through a CLI wrapper, no API key"

"""Rondo API example: GitHub Copilot as a provider (REQ-109 reqs 326-334).

What this demonstrates
----------------------
* The ``copilot:`` prefix. Every other provider is an HTTP API with a key.
  This one runs a local wrapper command (default ``copilot-ask``) once per
  dispatch and reads its answer from stdout.
* **Tiers pass through.** ``copilot:high``, ``copilot:default`` and
  ``copilot:low`` are handed to the wrapper as ``--tier high|mid|low``. Rondo
  holds no Copilot model names. The wrapper owns that list.
* **Prompt in, text out.** The run happens in a new empty directory, so the
  model sees the prompt and nothing of the folder you started in.
* ``cost_usd`` comes back ``0.0``. That means "no charge Rondo can see", not
  "free": the seat has its own request quota and Rondo does not track it.

Needs the wrapper on PATH. Point at a different one with::

    [providers.copilot]
    command = "/path/to/your-wrapper"

The wrapper must accept ``--quiet --file PATH -C DIR`` plus ``--tier T`` or
``--model NAME``, and print the answer on stdout.

There is no ``--timeout`` option here on purpose. How long a Copilot run may
take comes from the ``[timeouts]`` table in the config (req 331), not from the
dispatch call: a per-call value does not reach a provider adapter.

This script performs a **real** Copilot run.

Run::

    cd rondo && uv run python examples/api/copilot_cli_provider.py
    cd rondo && uv run python examples/api/copilot_cli_provider.py --tier high
"""

from __future__ import annotations

import argparse
import sys

from example_dispatch import banner, invoke_rondo

_SNIPPET = """
def average(values):
    return sum(values) / len(values)
"""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--tier", choices=("high", "default", "low"), default="low", help="Copilot tier")
    args = parser.parse_args()

    print(banner("Copilot as a CLI provider (live)"))
    prompt = (
        "Review this Python function. Name the one input that makes it fail, "
        "and the smallest fix. Two sentences at most.\n" + _SNIPPET
    )
    try:
        result = invoke_rondo(
            prompt=prompt,
            model=f"copilot:{args.tier}",
            dry_run=False,
            done_when="Review complete.",
        )
    except RuntimeError as exc:
        print(f"-ERROR- {exc}", file=sys.stderr)
        return 1

    print(f"Round status: {result.get('status')!r}")
    tasks = result.get("tasks") or []
    if not tasks:
        print("-ERROR- No tasks in response", file=sys.stderr)
        return 1

    t0 = tasks[0]
    print(f"Task status: {t0.get('status')!r}")
    if t0.get("status") != "done":
        # -- ERR_PROVIDER_DOWN here usually means the wrapper is not on PATH
        print(f"-ERROR- {t0.get('error_code')}: {t0.get('error_message')}", file=sys.stderr)
        return 1

    print(f"Cost Rondo can see: ${result.get('total_cost_usd', 0):.2f} (the seat's quota is not tracked)")
    print(f"Answer (trimmed): {(t0.get('raw_output') or '').strip()[:400]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
