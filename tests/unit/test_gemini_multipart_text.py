# SPDX-FileCopyrightText: 2026 Mark Hubers
# SPDX-License-Identifier: MIT
"""Regression: gemini adapter returned only parts[0].text, dropping the rest.

THE BUG (measured 2026-09-18, night shift): a 40-item JSON classification on
`gemini-flash-latest` came back cut at ~1 KB, mid-array, with no truncation
marker anywhere in Rondo. The same prompt on `gemini-flash-lite-latest` came
back complete. Thinking models split a long answer across several `parts`,
and may lead with a part flagged `"thought": true`. `_extract_text` read
`parts[0]["text"]` and silently discarded everything after it.

THE CONTRACT:
  - raw_output = concatenation of every part's `text`, in order
  - parts flagged `thought` are excluded (they are reasoning, not the answer)
  - a single-part response is unchanged behavior
  - missing candidates/parts still yields "" (req 070 gate), never raises

Every test drives the REAL GeminiAdapter with urllib.request.urlopen patched.

VER-001 verification matrix: multi-part join, thought parts dropped, req 070 gate.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

from rondo.adapters.gemini import GeminiAdapter

_MODEL = "gemini-2.5-flash"


def _mock_response(parts: list[dict]) -> MagicMock:
    """One Gemini 200 body with the given parts and a small usage block."""
    body = {
        "candidates": [{"content": {"parts": parts}}],
        "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 20},
    }
    resp = MagicMock()
    resp.read.return_value = json.dumps(body).encode("utf-8")
    resp.__enter__ = lambda s: s
    resp.__exit__ = MagicMock(return_value=False)
    return resp


def _dispatch(parts: list[dict]) -> str:
    adapter = GeminiAdapter(api_key="key")
    with patch("urllib.request.urlopen", return_value=_mock_response(parts)):
        result = adapter.dispatch(prompt="classify", model=_MODEL)
    assert result.status == "done", result
    return result.raw_output


def test_multipart_answer_is_joined_in_order() -> None:
    """A long answer split across parts must come back whole."""
    out = _dispatch([{"text": '[{"i": 0}, '}, {"text": '{"i": 1}, '}, {"text": '{"i": 2}]'}])
    assert out == '[{"i": 0}, {"i": 1}, {"i": 2}]', out
    assert json.loads(out) == [{"i": 0}, {"i": 1}, {"i": 2}]


def test_thought_parts_are_excluded() -> None:
    """Reasoning parts are not the answer and must not leak into raw_output."""
    out = _dispatch([{"thought": True, "text": "let me think..."}, {"text": "[]"}])
    assert out == "[]", out


def test_single_part_unchanged() -> None:
    """The common one-part case keeps its exact text."""
    assert _dispatch([{"text": "deep answer"}]) == "deep answer"


def test_missing_parts_yields_empty_not_raise() -> None:
    """Req 070 gate: an absent path is an empty answer, never an exception."""
    adapter = GeminiAdapter(api_key="key")
    body = {"candidates": [{"content": {}}], "usageMetadata": {}}
    resp = MagicMock()
    resp.read.return_value = json.dumps(body).encode("utf-8")
    resp.__enter__ = lambda s: s
    resp.__exit__ = MagicMock(return_value=False)
    with patch("urllib.request.urlopen", return_value=resp):
        result = adapter.dispatch(prompt="x", model=_MODEL)
    assert result.raw_output == ""


# -- sig: mgh-6201.cd.bd955f.60fc.c45d82
