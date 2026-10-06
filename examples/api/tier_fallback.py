# SPDX-FileCopyrightText: 2026 Mark Hubers
# SPDX-License-Identifier: MIT
# rondo-meta: mode=subprocess provider=anthropic category=config value="A blank model tier falls back to the next tier up, on every path"

"""Rondo API: Tier Fallback (REQ-109 req 325).

Each provider has three tiers: low (cheap_model), default (default_model),
high (best_model). Some vendors serve fewer models than that. xAI serves one
text tier, so only best_model is set for Grok.

A blank tier falls back to the next tier UP: low -> default -> high.
Only when nothing is set above does it fall back down. A tier word like
"low" is never sent to an API as a model name.

Free: no API calls. Runs against an in-memory config, not your real one.
"""

from rondo.model_registry import tier_model
from rondo.providers import load_providers_config, parse_model


def main() -> None:
    """Show how blank tiers resolve, per provider and per tier."""
    providers = {
        # -- all three set: each tier is itself.
        "gemini": {"cheap_model": "flash-lite", "default_model": "flash", "best_model": "pro"},
        # -- only high set: low and default go UP to it.
        "grok": {"best_model": "grok-4.7"},
        # -- low blank: goes UP to default, not all the way to high.
        "mistral": {"cheap_model": "", "default_model": "medium", "best_model": "large"},
    }

    print("provider  low          default      high")
    for name, cfg in providers.items():
        row = [tier_model(cfg, key) for key in ("cheap_model", "default_model", "best_model")]
        print(f"{name:<9} {row[0]:<12} {row[1]:<12} {row[2]}")

    # -- The provider:tier syntax goes through the same helper.
    load_providers_config({"providers": {n: {"enabled": True, **c} for n, c in providers.items()}})
    print(f"\nparse_model('grok:low')    -> {parse_model('grok:low')}")
    print(f"parse_model('mistral:low') -> {parse_model('mistral:low')}")


if __name__ == "__main__":
    main()
