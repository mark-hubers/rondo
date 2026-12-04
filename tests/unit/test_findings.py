# SPDX-FileCopyrightText: 2026 Mark Hubers
# SPDX-License-Identifier: MIT
"""Checked findings — a review finding must quote the change (REQ-120 Part A).

VER-001: Product acceptance / a reviewer's finding is checked against the diff by code.

No model, no network, no subprocess: text in, verdicts out. Every test here
builds its own small unified diff and its own reviewer answer.

TDD: written RED before rondo.findings exists.
"""

from __future__ import annotations

import json

import pytest

from rondo.findings import (
    FINDINGS_INSTRUCTION,
    STATUSES,
    DiffParseError,
    Finding,
    check_findings,
    parse_diff,
    parse_findings,
)

# -- One modified file (a removed line, two added lines, context around them)
# -- and one brand-new file.
_DIFF = """\
# receipt: R-0000 (text before the first diff line is ignored, req 002)
diff --git a/src/app.py b/src/app.py
index 1111111..2222222 100644
--- a/src/app.py
+++ b/src/app.py
@@ -10,6 +10,7 @@ def load(path):
     data = read(path)
     if not data:
-        return None
+        raise ValueError("empty file")
+    total = compute_total(data)
     return data

 def save(path, data):
diff --git a/src/new_mod.py b/src/new_mod.py
new file mode 100644
index 0000000..3333333
--- /dev/null
+++ b/src/new_mod.py
@@ -0,0 +1,3 @@
+def helper(value):
+    return value.strip()
+# end of helper
\\ No newline at end of file
"""


def _f(file: str, line: object, quote: str, severity: str = "HIGH", claim: str = "it breaks") -> Finding:
    return Finding(file=file, line=line, quote=quote, severity=severity, claim=claim)  # type: ignore[arg-type]


def _status(finding: Finding, diff: str = _DIFF) -> str:
    result = check_findings([finding], parse_diff(diff))
    return result.checked[0].status


# -- ──────────────────────────────────────────────────────────────
# --  req 001-003: the diff parser
# -- ──────────────────────────────────────────────────────────────


def test_parser_numbers_the_new_side() -> None:
    """Req001: added and context lines carry their NEW-side line numbers."""
    files = parse_diff(_DIFF).files
    app = files["src/app.py"]
    assert app.new_lines[10] == "    data = read(path)"
    assert app.new_lines[12] == '        raise ValueError("empty file")'
    assert app.new_lines[13] == "    total = compute_total(data)"
    assert app.new_lines[14] == "    return data"
    assert app.added == {12, 13}


def test_parser_keeps_removed_lines_with_old_side_numbers() -> None:
    """Req001: a removed line is known by its OLD-side line number."""
    app = parse_diff(_DIFF).files["src/app.py"]
    assert app.removed == {12: "        return None"}


def test_parser_handles_a_new_file_and_ignores_the_no_newline_marker() -> None:
    """Req001 + 002: /dev/null marks a new file; the backslash line is not content."""
    new = parse_diff(_DIFF).files["src/new_mod.py"]
    assert new.new_lines == {1: "def helper(value):", 2: "    return value.strip()", 3: "# end of helper"}
    assert new.added == {1, 2, 3}
    assert new.removed == {}


def test_parser_knows_a_deleted_file_by_its_old_name() -> None:
    """Req001: `+++ /dev/null` is a deleted file. It is in the diff, with only removed lines."""
    diff = (
        "diff --git a/old.py b/old.py\ndeleted file mode 100644\n--- a/old.py\n+++ /dev/null\n"
        "@@ -1,2 +0,0 @@\n-first = 1\n-second = 2\n"
    )
    old = parse_diff(diff).files["old.py"]
    assert old.new_lines == {}
    assert old.removed == {1: "first = 1", 2: "second = 2"}


def test_parser_knows_a_rename_by_its_new_name() -> None:
    """Req002."""
    diff = (
        "diff --git a/before.py b/after.py\nsimilarity index 90%\nrename from before.py\nrename to after.py\n"
        "--- a/before.py\n+++ b/after.py\n@@ -1,1 +1,1 @@\n-value = 1\n+value = 2\n"
    )
    assert list(parse_diff(diff).files) == ["after.py"]


def test_parser_skips_a_binary_file_notice() -> None:
    """Req002: a binary notice is not a hunk and is not an error."""
    diff = (
        "diff --git a/logo.png b/logo.png\nindex 1..2 100644\nBinary files a/logo.png and b/logo.png differ\n"
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1,1 +1,1 @@\n-x = 1\n+x = 2000\n"
    )
    assert parse_diff(diff).files["a.py"].new_lines == {1: "x = 2000"}


def test_a_hunk_header_without_counts_means_one_line() -> None:
    """Req001: `@@ -3 +3 @@` is legal unified diff for a one-line hunk."""
    diff = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -3 +3 @@\n-old_value = 1\n+new_value = 2\n"
    assert parse_diff(diff).files["a.py"].new_lines == {3: "new_value = 2"}


@pytest.mark.parametrize(
    "bad",
    [
        "@@ -1,2 +1,2 @@\n-a\n+b\n",  # -- a hunk with no file header before it
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ nonsense @@\n+b\n",  # -- unreadable hunk header
    ],
)
def test_a_diff_that_cannot_be_parsed_raises(bad: str) -> None:
    """Req003: never treated as an empty diff."""
    with pytest.raises(DiffParseError):
        parse_diff(bad)


def test_an_empty_diff_is_empty_not_an_error() -> None:
    """Req003, the other side: no text at all is a diff with no files."""
    assert parse_diff("").files == {}


# -- ──────────────────────────────────────────────────────────────
# --  req 004-006: reading the reviewer's answer
# -- ──────────────────────────────────────────────────────────────


def _answer(findings: list[dict[str, object]], before: str = "Here is my review.") -> str:
    return f"{before}\n\n```json\n{json.dumps({'findings': findings}, indent=2)}\n```\n"


def test_findings_are_read_from_the_json_block() -> None:
    """Req004."""
    parsed = parse_findings(
        _answer(
            [
                {
                    "file": "src/app.py",
                    "line": 13,
                    "quote": "total = compute_total(data)",
                    "severity": "HIGH",
                    "claim": "x",
                }
            ]
        )
    )
    assert parsed.parsed is True
    assert len(parsed.findings) == 1
    first = parsed.findings[0]
    assert (first.file, first.line, first.quote, first.severity, first.claim) == (
        "src/app.py",
        13,
        "total = compute_total(data)",
        "HIGH",
        "x",
    )
    assert first.malformed is False


def test_the_last_findings_block_wins() -> None:
    """Req004: an example block earlier in the answer is not the answer."""
    example = '```json\n{"findings": [{"file": "example.py", "line": 1, "quote": "example", "severity": "LOW", "claim": "e"}]}\n```'
    real = _answer(
        [{"file": "src/app.py", "line": 13, "quote": "total = compute_total(data)", "severity": "HIGH", "claim": "x"}],
        before=example,
    )
    parsed = parse_findings(real)
    assert [f.file for f in parsed.findings] == ["src/app.py"]


def test_no_block_is_not_zero_findings() -> None:
    """Req005: "found nothing" and "could not read the reviewer" stay different facts."""
    unreadable = parse_findings("I looked and it all seems fine to me.")
    nothing = parse_findings(_answer([]))
    assert unreadable.parsed is False
    assert unreadable.findings == []
    assert nothing.parsed is True
    assert nothing.findings == []


@pytest.mark.parametrize(
    "text",
    [
        "```json\n{not json at all\n```",
        '```json\n{"something_else": []}\n```',
        '```json\n{"findings": "not a list"}\n```',
        '```json\n["a", "list", "not", "an", "object"]\n```',
    ],
)
def test_a_block_that_is_not_a_findings_object_is_unreadable(text: str) -> None:
    """Req005."""
    assert parse_findings(text).parsed is False


def test_a_broken_entry_is_kept_and_marked_and_does_not_stop_the_rest() -> None:
    """Req006."""
    parsed = parse_findings(
        _answer(
            [
                {"file": "src/app.py", "quote": "total = compute_total(data)"},  # -- no line
                {
                    "file": "src/app.py",
                    "line": "thirteen",
                    "quote": "total = compute_total(data)",
                    "severity": "LOW",
                    "claim": "c",
                },
                "not even an object",
                {
                    "file": "src/app.py",
                    "line": 13,
                    "quote": "total = compute_total(data)",
                    "severity": "HIGH",
                    "claim": "ok",
                },
            ]
        )
    )
    assert parsed.parsed is True
    assert [f.malformed for f in parsed.findings] == [True, True, True, False]


def test_a_true_or_false_line_number_is_malformed() -> None:
    """Req006: in Python `True` is an integer. It is not a line number."""
    parsed = parse_findings(
        _answer([{"file": "a.py", "line": True, "quote": "some text here", "severity": "LOW", "claim": "c"}])
    )
    assert parsed.findings[0].malformed is True


# -- ──────────────────────────────────────────────────────────────
# --  req 007-012: one status per finding
# -- ──────────────────────────────────────────────────────────────


def test_the_status_list_is_closed() -> None:
    """Req007."""
    assert set(STATUSES) == {
        "verified",
        "wrong_line",
        "wrong_file",
        "removed_line",
        "not_in_diff",
        "outside_diff",
        "not_shown",
        "no_quote",
        "malformed",
    }


def test_verified_on_an_added_line() -> None:
    """Req008."""
    assert _status(_f("src/app.py", 13, "    total = compute_total(data)")) == "verified"


def test_verified_on_a_context_line() -> None:
    """Req008: a context line is real text of the new file too."""
    assert _status(_f("src/app.py", 14, "return data")) == "verified"


@pytest.mark.parametrize(
    "quote",
    [
        "total = compute_total(data)",  # -- indentation dropped
        "+    total = compute_total(data)",  # -- the diff's own + copied along
        "   +    total = compute_total(data)   ",  # -- and padded
    ],
)
def test_verified_ignores_edge_whitespace_and_one_copied_diff_marker(quote: str) -> None:
    """Req008."""
    assert _status(_f("src/app.py", 13, quote)) == "verified"


@pytest.mark.parametrize(
    "quote",
    [
        "TOTAL = compute_total(data)",  # -- case
        "total  =  compute_total(data)",  # -- inner spacing
        "total = compute_total(dat)",  # -- one character short
    ],
)
def test_nothing_else_is_forgiven(quote: str) -> None:
    """Req008: case and inner spacing must match. A near miss is not a match."""
    assert _status(_f("src/app.py", 13, quote)) == "not_in_diff"


def test_a_quote_that_is_only_part_of_the_line_is_not_verified() -> None:
    """Req008: the quote is the whole line, not a piece of it."""
    assert _status(_f("src/app.py", 13, "compute_total(data)")) == "not_in_diff"


def test_wrong_line_says_where_it_really_is() -> None:
    """Req009."""
    result = check_findings([_f("src/app.py", 40, "total = compute_total(data)")], parse_diff(_DIFF))
    checked = result.checked[0]
    assert checked.status == "wrong_line"
    assert checked.found_at == [13]


def test_wrong_file_names_the_file_it_is_in() -> None:
    """Req009."""
    result = check_findings([_f("src/app.py", 13, "return value.strip()")], parse_diff(_DIFF))
    checked = result.checked[0]
    assert checked.status == "wrong_file"
    assert checked.found_in == ["src/new_mod.py"]


def test_a_removed_line_is_its_own_status() -> None:
    """Req010: a finding about deleted code can be real."""
    assert _status(_f("src/app.py", 12, "return None")) == "removed_line"


def test_a_file_the_diff_never_touched_is_unchecked_not_false() -> None:
    """Req011."""
    assert _status(_f("src/caller.py", 88, "result = load(path)")) == "outside_diff"


def test_a_quote_that_is_nowhere_is_not_in_diff() -> None:
    """Req012."""
    assert _status(_f("src/app.py", 13, "os.system(user_input)")) == "not_in_diff"


@pytest.mark.parametrize("quote", ["", "    ", "}", "+ }", "), "])
def test_an_empty_or_tiny_quote_proves_nothing(quote: str) -> None:
    """Req012: fewer than 4 non-space characters matches everywhere."""
    assert _status(_f("src/app.py", 13, quote)) == "no_quote"


def test_a_malformed_finding_keeps_that_status() -> None:
    """Req007."""
    parsed = parse_findings(_answer([{"file": "src/app.py", "quote": "total = compute_total(data)"}]))
    result = check_findings(parsed.findings, parse_diff(_DIFF))
    assert result.checked[0].status == "malformed"


def test_a_path_with_a_diff_prefix_or_dot_slash_still_names_the_file() -> None:
    """Req008: reviewers copy `b/src/app.py` from the diff header, or write `./src/app.py`."""
    assert _status(_f("b/src/app.py", 13, "total = compute_total(data)")) == "verified"
    assert _status(_f("./src/app.py", 13, "total = compute_total(data)")) == "verified"


# -- ──────────────────────────────────────────────────────────────
# --  req 013-014: nothing dropped, one source for the format
# -- ──────────────────────────────────────────────────────────────


def test_nothing_is_silently_dropped() -> None:
    """Req013: every finding comes back, grouped and counted."""
    findings = [
        _f("src/app.py", 13, "total = compute_total(data)"),
        _f("src/app.py", 40, "total = compute_total(data)"),
        _f("src/app.py", 13, "os.system(user_input)"),
        _f("src/caller.py", 1, "result = load(path)"),
        _f("src/app.py", 13, ""),
    ]
    result = check_findings(findings, parse_diff(_DIFF))
    assert len(result.checked) == len(findings)
    assert sum(result.counts.values()) == len(findings)
    assert set(result.counts) == set(STATUSES)
    assert result.counts["verified"] == 1
    assert result.counts["wrong_line"] == 1
    assert result.counts["not_in_diff"] == 1
    assert result.counts["outside_diff"] == 1
    assert result.counts["no_quote"] == 1
    assert [c.finding for c in result.by_status("verified")] == [findings[0]]


def test_no_findings_is_a_result_with_all_zero_counts() -> None:
    """Req013."""
    result = check_findings([], parse_diff(_DIFF))
    assert result.checked == []
    assert result.counts == dict.fromkeys(STATUSES, 0)


def test_the_instruction_text_carries_an_example_that_parses() -> None:
    """Req014: the format reviewers are shown is the format the parser reads."""
    parsed = parse_findings(FINDINGS_INSTRUCTION)
    assert parsed.parsed is True
    assert len(parsed.findings) >= 1
    assert all(not f.malformed for f in parsed.findings)
    for word in ("file", "line", "quote", "severity", "claim"):
        assert word in FINDINGS_INSTRUCTION


# -- ──────────────────────────────────────────────────────────────
# --  Found by the two-model review of the spec, 2026-12-03 (gpt-6.1-sol and
# --  grok-4.7 both ran the first version of this module). Each test below
# --  failed before its fix.
# -- ──────────────────────────────────────────────────────────────


def _one_file(body: str, header: str = "@@ -1 +1 @@", name: str = "a.py") -> str:
    return f"diff --git a/{name} b/{name}\n--- a/{name}\n+++ b/{name}\n{header}\n{body}"


def test_a_real_leading_minus_is_not_stripped_into_a_false_verified() -> None:
    """Req008: `-amount` became `amount`. A finding quoting `-amount` quotes the REMOVED line.

    The first version stripped the leading `-` as a copied diff marker, matched
    `amount` on the new side, and called it verified.
    """
    diff = _one_file("--amount\n+amount\n")
    assert _status(_f("a.py", 1, "-amount"), diff) == "removed_line"
    assert _status(_f("a.py", 1, "amount"), diff) == "verified"


def test_a_copied_marker_is_still_forgiven_when_the_exact_text_is_nowhere() -> None:
    """Req008: the stripped form is tried only after the exact form matched nothing at all."""
    diff = _one_file("-old_value = 1\n+new_value = 2\n")
    assert _status(_f("a.py", 1, "+new_value = 2"), diff) == "verified"
    assert _status(_f("a.py", 1, "-old_value = 1"), diff) == "removed_line"


def test_a_broken_final_block_does_not_fall_back_to_an_earlier_one() -> None:
    """Req004 + 005: the LAST json block is the answer. If it cannot be read, nothing was read.

    Falling back turned an unreadable review into "found nothing".
    """
    example = '```json\n{"findings": []}\n```'
    assert parse_findings(example + '\n\nMy review:\n```json\n{"findings": [{"file":"a.py"\n```\n').parsed is False
    # -- and a final block that was never closed at all
    assert parse_findings(example + '\n\nMy review:\n```json\n{"findings": [{"file":"a.py"').parsed is False


def test_an_untouched_file_is_unchecked_even_when_its_text_exists_elsewhere() -> None:
    """Req011: ordinary text shared with a changed file does not make the caller's name wrong."""
    diff = _one_file("-    return 0\n+    return None\n")
    result = check_findings([_f("caller.py", 20, "return None")], parse_diff(diff))
    assert result.checked[0].status == "outside_diff"
    assert result.checked[0].found_in == ["a.py"]  # -- kept as a hint, not as a verdict


def test_a_line_the_diff_does_not_show_is_unchecked_not_false() -> None:
    """Req015: the file is in the diff, the cited line is outside every hunk. Nobody can tell."""
    diff = _one_file(" before = 1\n-old_value = 1\n+new_value = 2\n", header="@@ -10,2 +10,2 @@")
    assert _status(_f("a.py", 80, "return sanitize(data)"), diff) == "not_shown"
    # -- but a line the diff DOES show, quoted wrongly, is still plainly wrong
    assert _status(_f("a.py", 11, "return sanitize(data)"), diff) == "not_in_diff"


def test_the_named_file_is_looked_at_before_any_other() -> None:
    """Req007 order: removed in the named file beats added in another file."""
    diff = _one_file("-shared_text_xx = 1\n+other = 2\n") + _one_file("-gone = 0\n+shared_text_xx = 1\n", name="b.py")
    assert _status(_f("a.py", 1, "shared_text_xx = 1"), diff) == "removed_line"


def test_a_tiny_quote_is_never_verified_even_on_its_own_line() -> None:
    """Req012 beats req 008: `}` at the cited line is still no quote."""
    diff = _one_file("-old_value = 1\n+}\n")
    assert _status(_f("a.py", 1, "}"), diff) == "no_quote"


def test_a_binary_file_is_in_the_diff_but_shows_no_lines() -> None:
    """Req002 + 015: a changed binary file was touched. It is not `outside_diff`."""
    diff = "diff --git a/x.bin b/x.bin\nindex 1..2 100644\nBinary files a/x.bin and b/x.bin differ\n"
    parsed = parse_diff(diff)
    assert list(parsed.files) == ["x.bin"]
    assert parsed.files["x.bin"].binary is True
    assert _status(_f("x.bin", 1, "some text here"), diff) == "not_shown"


def test_a_quoted_header_path_is_decoded() -> None:
    """Req001: git writes unusual paths in C-style quotes. The file is known by its real name."""
    diff = 'diff --git "a/tab\\tname.py" "b/tab\\tname.py"\n--- "a/tab\\tname.py"\n+++ "b/tab\\tname.py"\n@@ -1 +1 @@\n-old_value = 1\n+new_value = 2\n'
    assert list(parse_diff(diff).files) == ["tab\tname.py"]
    assert _status(_f("tab\tname.py", 1, "new_value = 2"), diff) == "verified"


def test_a_quoted_header_path_with_octal_bytes_is_decoded_as_utf8() -> None:
    """Req001: git writes non-ASCII bytes as octal escapes inside the quotes."""
    diff = 'diff --git "a/caf\\303\\251.py" "b/caf\\303\\251.py"\n--- "a/caf\\303\\251.py"\n+++ "b/caf\\303\\251.py"\n@@ -1 +1 @@\n-old_value = 1\n+new_value = 2\n'
    assert list(parse_diff(diff).files) == ["café.py"]


def test_a_rename_with_no_content_change_is_in_the_diff() -> None:
    """Req001: no ---/+++ lines at all. The name comes from `rename to`."""
    diff = "diff --git a/old.py b/new.py\nsimilarity index 100%\nrename from old.py\nrename to new.py\n"
    parsed = parse_diff(diff)
    assert list(parsed.files) == ["new.py"]
    assert _status(_f("new.py", 3, "anything at all"), diff) == "not_shown"


def test_a_plain_diff_without_a_diff_git_line_is_read() -> None:
    """Req001: `diff -u` output has only the ---/+++ pair."""
    diff = "--- a/foo.py\n+++ b/foo.py\n@@ -1 +1 @@\n-old_value = 1\n+new_value = 2\n"
    assert list(parse_diff(diff).files) == ["foo.py"]


# -- ──────────────────────────────────────────────────────────────
# --  Found by the two-model review of the built checker, 2026-12-03
# --  (gpt-6.1-sol and grok-4.7 both ran it). Each test failed before its fix.
# -- ──────────────────────────────────────────────────────────────

_REAL: dict[str, object] = {"file": "a.py", "line": 1, "quote": "new_value = 2", "severity": "HIGH", "claim": "c"}


def test_a_jsonl_block_is_not_a_json_block() -> None:
    """Req004: the tag is exactly `json`. A later `jsonl` block does not replace the findings."""
    parsed = parse_findings(_answer([_REAL]) + '\n```jsonl\n{"findings": []}\n```\n')
    assert parsed.parsed is True
    assert len(parsed.findings) == 1


@pytest.mark.parametrize("text", ['_FENCE = "```"', "see the ```json block", "```python"])
def test_backticks_inside_a_quote_or_claim_do_not_end_the_block(text: str) -> None:
    """Req004: a fence is a line of its own. Backticks inside a JSON string are just text."""
    parsed = parse_findings(_answer([{**_REAL, "quote": text, "claim": text}]))
    assert parsed.parsed is True
    assert parsed.findings[0].quote == text


def test_a_file_name_with_a_leading_space_is_its_own_file() -> None:
    """Req011: the name is looked up as given first. Trimming must not pick a different file."""
    diff = _one_file("-old_value = 1\n+normal_value = 2\n", name="app.py") + _one_file(
        "-old_value = 1\n+spaced_value = 3\n", name=" app.py"
    )
    assert list(parse_diff(diff).files) == ["app.py", " app.py"]
    assert _status(_f(" app.py", 1, "spaced_value = 3"), diff) == "verified"
    assert _status(_f(" app.py", 1, "normal_value = 2"), diff) == "wrong_file"


def test_a_rename_target_keeps_a_leading_b_directory() -> None:
    """Req001: `rename to` is a real path. A directory named `b` is not a diff prefix."""
    diff = "diff --git a/old.py b/b/new.py\nsimilarity index 100%\nrename from old.py\nrename to b/new.py\n"
    diff += _one_file("-old_value = 1\n+new_value = 2\n", name="new.py")
    assert list(parse_diff(diff).files) == ["b/new.py", "new.py"]
    assert _status(_f("b/new.py", 1, "new_value = 2"), diff) == "not_shown"


@pytest.mark.parametrize(
    "body",
    [
        "-old_value = 1\n+new_value = 2\n",  # -- owes one context line; the final newline is not a line
        " real_line = 1\n",
    ],
)
def test_a_cut_off_hunk_that_ends_with_a_newline_raises(body: str) -> None:
    """Req003: the text's last newline ends the last line. It is not a blank context line."""
    with pytest.raises(DiffParseError):
        parse_diff(_one_file(body, header="@@ -1,2 +1,2 @@"))


def test_a_real_blank_context_line_at_the_end_is_still_read() -> None:
    """Req001: a trimmed blank context line as the last line of a diff is content."""
    parsed = parse_diff(_one_file("-old_value = 1\n+new_value = 2\n\n", header="@@ -1,2 +1,2 @@"))
    assert parsed.files["a.py"].new_lines == {1: "new_value = 2", 2: ""}


@pytest.mark.parametrize("extra", ["+lost_value = 3\n", "-lost_value = 3\n", " lost_value = 3\n"])
def test_content_after_a_hunk_is_full_raises(extra: str) -> None:
    """Req003: a hunk with more lines than its header says is not silently shortened."""
    with pytest.raises(DiffParseError):
        parse_diff(_one_file("-old_value = 1\n+new_value = 2\n" + extra))


def test_a_mail_signature_after_the_last_hunk_is_not_content() -> None:
    """Req002: `git format-patch` ends a patch with a `-- ` line and a version."""
    parsed = parse_diff(_one_file("-old_value = 1\n+new_value = 2\n") + "-- \n2.39.0\n\n")
    assert parsed.files["a.py"].new_lines == {1: "new_value = 2"}


def test_a_short_hunk_does_not_swallow_the_next_files_headers() -> None:
    """Req003: plain diff, no `diff --git`. The first hunk is cut short and the next file follows."""
    diff = "--- a/a.py\n+++ b/a.py\n@@ -1,2 +1,2 @@\n same = 1\n"
    diff += "--- a/b.py\n+++ b/b.py\n@@ -1 +1 @@\n-old_value = 1\n+new_value = 2\n"
    with pytest.raises(DiffParseError):
        parse_diff(diff)


def test_a_mode_only_change_is_in_the_diff() -> None:
    """Req002: the file changed and the diff shows no lines of it. That is not `outside_diff`."""
    diff = "diff --git a/run.sh b/run.sh\nold mode 100644\nnew mode 100755\n"
    assert list(parse_diff(diff).files) == ["run.sh"]
    assert _status(_f("run.sh", 1, "#!/bin/sh"), diff) == "not_shown"


def test_a_copy_with_no_content_change_is_in_the_diff() -> None:
    """Req001: `copy to`, like `rename to`, names a file that has no ---/+++ pair."""
    diff = "diff --git a/old.py b/new.py\nsimilarity index 100%\ncopy from old.py\ncopy to new.py\n"
    assert list(parse_diff(diff).files) == ["new.py"]


def test_a_binary_file_in_a_directory_named_b_keeps_its_whole_name() -> None:
    """Req002: ` b/` can be inside the path. The name is not cut at it."""
    diff = "diff --git a/dir b/file.bin b/dir b/file.bin\nindex 1..2 100644\n"
    diff += "Binary files a/dir b/file.bin and b/dir b/file.bin differ\n"
    assert list(parse_diff(diff).files) == ["dir b/file.bin"]


def test_a_quoted_header_path_with_a_timestamp_is_decoded() -> None:
    """Req001: plain `diff -u` puts a tab and a time after the name, quoted or not."""
    diff = '--- "a/tab\\tname.py"\t2026-12-03 12:00:00\n+++ "b/tab\\tname.py"\t2026-12-03 12:00:01\n'
    diff += "@@ -1 +1 @@\n-old_value = 1\n+new_value = 2\n"
    assert list(parse_diff(diff).files) == ["tab\tname.py"]


# -- ──────────────────────────────────────────────────────────────
# --  Review round 2 of the built checker, 2026-12-03. The first four failed
# --  before their fix. The last two lock in a choice a reviewer questioned.
# -- ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("name", [" a.py", "a.py ", "\ta.py"])
def test_a_padded_file_name_is_not_quietly_matched_to_another_file(name: str) -> None:
    """Req011: only `./` and a copied a/ or b/ are forgiven. A padded name is a different name."""
    assert _status(_f(name, 1, "new_value = 2"), _one_file("-old_value = 1\n+new_value = 2\n")) == "outside_diff"


@pytest.mark.parametrize(
    ("notice", "name"),
    [
        ("Binary files old.bin and new.bin differ", "new.bin"),  # -- what plain `diff -u` prints
        ("Binary files foo.bin and foo.bin differ", "foo.bin"),
        ("Binary files /dev/null and new.bin differ", "new.bin"),
        ("Binary files old.bin and /dev/null differ", "old.bin"),
    ],
)
def test_a_plain_binary_notice_is_a_file_of_the_diff(notice: str, name: str) -> None:
    """Req002: `diff -u` writes no a/ or b/. The file still changed."""
    parsed = parse_diff(notice + "\n")
    assert list(parsed.files) == [name]
    assert parsed.files[name].binary is True
    assert _status(_f(name, 1, "some text here"), notice + "\n") == "not_shown"


def test_a_renamed_binary_file_is_marked_binary() -> None:
    """Req002: the rename names the file, the notice says it is binary."""
    diff = "diff --git a/old.bin b/new.bin\nsimilarity index 90%\nrename from old.bin\nrename to new.bin\n"
    diff += "Binary files a/old.bin and b/new.bin differ\n"
    parsed = parse_diff(diff)
    assert list(parsed.files) == ["new.bin"]
    assert parsed.files["new.bin"].binary is True


def test_a_hunk_number_too_long_to_be_a_number_is_a_parse_error() -> None:
    """Req003: Python refuses to turn 4,301 digits into an int. That must not leak as ValueError."""
    with pytest.raises(DiffParseError):
        parse_diff(_one_file("-old_value = 1\n+new_value = 2\n", header="@@ -" + "1" * 4301 + " +1 @@"))


def test_a_quoted_path_that_is_not_valid_text_does_not_raise() -> None:
    """Req003: a lone surrogate in a quoted path is replaced, not raised as UnicodeEncodeError."""
    diff = '--- "a/bad\ud800.py"\n+++ "b/bad\ud800.py"\n@@ -1 +1 @@\n-old_value = 1\n+new_value = 2\n'
    assert len(parse_diff(diff).files) == 1


def test_a_series_of_mailed_patches_is_read_patch_by_patch() -> None:
    """Req002, a choice: the `-- ` line ends ONE patch. The next mail's patch is still read.

    A reviewer asked for everything after the signature to be ignored. A
    `git format-patch` series puts the next patch right there.
    """
    series = _one_file("-old_value = 1\n+new_value = 2\n") + "-- \n2.39.0\n\nFrom abc Mon Sep 17 00:00:00 2001\n"
    series += "Subject: [PATCH 2/2] next\n---\n" + _one_file("-old_value = 1\n+other_value = 3\n", name="b.py")
    assert list(parse_diff(series).files) == ["a.py", "b.py"]


def test_the_json_tag_is_matched_without_regard_to_case() -> None:
    """Req004, a choice: a block tagged JSON is a json block. The last one is the answer."""
    assert len(parse_findings("```JSON\n" + json.dumps({"findings": [_REAL]}) + "\n```\n").findings) == 1


def test_a_bare_double_dash_is_not_a_mail_signature() -> None:
    """Req002 + 003, review round 3: the signature is `-- ` with its space.

    A bare `--` after a full hunk is a surplus removed line. Taking it for a
    signature let the `+` lines after it disappear without an error.
    """
    with pytest.raises(DiffParseError):
        parse_diff(_one_file("-old_value = 1\n+new_value = 2\n") + "--\n+lost_value = 3\n")


# -- sig: mgh-6201.cd.bd955f.b82b.3c687e
