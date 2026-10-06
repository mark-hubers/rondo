# SPDX-FileCopyrightText: 2026 Mark Hubers
# SPDX-License-Identifier: MIT
"""Tier fallback — REQ-109 req 325: a missing tier falls back to the next tier UP.

VER-001 verification matrix: provider tier resolution (REQ-109 reqs 041-045, 325).

Driver (2026-10-05): xAI serves one text-model tier, so the config copied
grok-4.3 into all three slots. A blank slot used to resolve to "" and the
literal word "low" was sent as the model name. Now low -> mid -> high, and
only if nothing is set above does it fall back down. Every resolution path
(resolve_tier, rondo_cloud, _normalize_provider_model, review_file, ai-review
merge) MUST agree, so each one is pinned here.
"""

from __future__ import annotations

import json
import textwrap

import pytest

import rondo.providers as _p
from rondo.model_registry import tier_model

GROK_BEST_ONLY = {"enabled": True, "best_model": "grok-4.7"}


class TestTierModelHelper:
    """The one pure helper every path calls."""

    @pytest.mark.parametrize(
        ("cfg", "key", "expected"),
        [
            # -- exact tier set -> that tier.
            ({"cheap_model": "c", "default_model": "d", "best_model": "b"}, "cheap_model", "c"),
            ({"cheap_model": "c", "default_model": "d", "best_model": "b"}, "default_model", "d"),
            ({"cheap_model": "c", "default_model": "d", "best_model": "b"}, "best_model", "b"),
            # -- missing tier -> next one UP.
            ({"default_model": "d", "best_model": "b"}, "cheap_model", "d"),
            ({"best_model": "b"}, "cheap_model", "b"),
            ({"cheap_model": "c", "best_model": "b"}, "default_model", "b"),
            # -- blank and whitespace count as missing.
            ({"cheap_model": "  ", "default_model": "", "best_model": "b"}, "cheap_model", "b"),
            # -- nothing above -> last resort DOWN (never send a tier word as a model).
            ({"cheap_model": "c", "default_model": "d"}, "best_model", "d"),
            ({"cheap_model": "c"}, "best_model", "c"),
            ({"cheap_model": "c"}, "default_model", "c"),
            # -- nothing at all, or unknown key -> "".
            ({}, "cheap_model", ""),
            ({"best_model": "b"}, "ultra_model", ""),
        ],
    )
    def test_fallback_ladder(self, cfg: dict, key: str, expected: str) -> None:
        """Requested tier, else next tier up, else next tier down, else ''."""
        assert tier_model(cfg, key) == expected

    def test_value_is_stripped(self) -> None:
        """Surrounding whitespace in a configured model is removed."""
        assert tier_model({"best_model": " grok-4.7 "}, "cheap_model") == "grok-4.7"


class TestEveryPathFallsBackUp:
    """Each resolution path sends grok-4.7 for low/default when only best is set."""

    @pytest.fixture(autouse=True)
    def _grok_best_only(self) -> None:
        _p._providers_config.clear()
        _p.load_providers_config({"providers": {"grok": dict(GROK_BEST_ONLY)}})

    @pytest.mark.parametrize("tier", ["low", "default", "high"])
    def test_resolve_tier(self, tier: str) -> None:
        """providers.resolve_tier (the provider:tier syntax, req 042)."""
        assert _p.resolve_tier("grok", tier) == "grok-4.7"

    @pytest.mark.parametrize("tier", ["low", "default"])
    def test_parse_model_never_sends_tier_word(self, tier: str) -> None:
        """grok:low must not reach the API as model 'low'."""
        assert _p.parse_model(f"grok:{tier}") == ("grok", "grok-4.7")

    @pytest.mark.parametrize("tier", ["low", "default"])
    def test_normalize_provider_model(self, tier: str) -> None:
        """Bare provider name in multi_review resolves through the fallback."""
        from rondo.mcp_compose import _normalize_provider_model

        assert _normalize_provider_model("grok", tier=tier) == "grok:grok-4.7"

    def test_rondo_cloud(self, tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
        """rondo_cloud tier lookup (req 051): low lands on mid, the next tier UP."""
        from rondo.mcp_tools import rondo_cloud

        # -- rondo_cloud reads the TOML itself; never let it see the live config.
        # -- mid is set so low must land on mid. A bare "grok" would be
        # -- re-resolved downstream at high and pass by accident. cheap_model is
        # -- present but blank: the old .get(key, default) only covered a missing key.
        cfg = tmp_path / "config.toml"
        cfg.write_text(
            '[providers.grok]\nenabled = true\ncheap_model = ""\ndefault_model = "grok-mid"\nbest_model = "grok-4.7"\n',
            encoding="utf-8",
        )
        monkeypatch.setenv("RONDO_CONFIG", str(cfg))
        out = json.loads(rondo_cloud(prompt="x", tier="low", count=1, dry_run=True))
        assert [r["provider"] for r in out["per_provider"]] == ["grok:grok-mid"]

    def test_rondo_models_reports_resolved_tiers(self) -> None:
        """The rondo_models catalog shows what config resolves, not a hardcoded list."""
        from rondo.mcp_tools import rondo_models

        grok = next(p for p in json.loads(rondo_models())["providers"] if p["name"] == "grok")
        assert grok["tiers"] == {"high": "grok-4.7", "default": "grok-4.7", "low": "grok-4.7"}
        assert grok["models"] == ["grok-4.7"]

    def test_review_file_profile_resolution(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """rondo_review_file resolves low to the next tier UP (mid), not to high."""
        import rondo.config
        from rondo.mcp_compose import rondo_review_file

        # -- mid is set here so low must land on mid. A bare "grok" would be
        # -- re-resolved downstream at high and pass by accident.
        _p._providers_config.clear()
        _p.load_providers_config(
            {"providers": {"grok": {"enabled": True, "default_model": "grok-mid", **GROK_BEST_ONLY}}}
        )
        monkeypatch.setattr(
            rondo.config, "get_rondo_config", lambda: {"cloud": {"profiles": {"review": {"providers": ["grok"]}}}}
        )
        out = json.loads(rondo_review_file(path="README.md", tier="low", dry_run=True))
        assert [r["provider"] for r in out["per_provider"]] == ["grok:grok-mid"]


def test_multi_review_default_list_names_no_retired_model() -> None:
    """rondo_multi_review with no providers used grok:grok-3 (retired upstream)."""
    from rondo.mcp_compose import rondo_multi_review

    out = json.loads(rondo_multi_review(prompt="x", providers="", dry_run=True))
    assert [r["provider"] for r in out["per_provider"]] == [
        "local:qwen2.5:32b",
        "gemini:gemini-flash-latest",
        "grok:grok-4.7",
    ]


def test_jury_default_uses_tiers_on_both_sides() -> None:
    """Default jurors resolve through config tiers (and req 325), never a pinned grok ID."""
    from rondo.jury import DEFAULT_JURORS

    assert DEFAULT_JURORS == ["gemini:high", "grok:high"]


def test_ai_review_merge_falls_back_up(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """ai-review fast/standard rows take best_model when cheap/default are blank."""
    from rondo.review_tiers import merge_ai_review_tiers

    cfg = tmp_path / "config.toml"
    cfg.write_text(
        textwrap.dedent(
            """
            [providers.grok]
            enabled = true
            best_model = "grok-4.7"
            """
        ).strip(),
        encoding="utf-8",
    )
    monkeypatch.setenv("RONDO_CONFIG_PATH", str(cfg))
    builtin = {"best": {"grok": "old"}, "standard": {"grok": "old"}, "fast": {"grok": "old"}}
    out = merge_ai_review_tiers(builtin)
    assert out["best"]["grok"] == out["standard"]["grok"] == out["fast"]["grok"] == "grok-4.7"


# -- sig: mgh-6201.cd.bd955f.be72.59c9ba
