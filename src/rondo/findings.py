# SPDX-FileCopyrightText: 2026 Mark Hubers
# SPDX-License-Identifier: MIT
"""Checked findings — a review finding must quote the change (Rondo-REQ-120 Part A).

A model reviewing a change can name a line that is not there. This module
checks that with plain code: the reviewer returns each finding with a file, a
line number and the exact text of the line, and `check_findings` looks for
that text in the diff.

`verified` means the finding points at real text in the change. It does NOT
mean the claim about that text is true.

Three statuses mean "the diff cannot tell", and are never to be read as
"false": `outside_diff` (a file the change did not touch), `not_shown` (a
line of a touched file that no hunk shows) and `removed_line`.

Nothing is dropped. Every finding comes back with one status from STATUSES,
and the counts say how many of each.

Import direction: leaf. Standard library only. No model, no network, no
subprocess: text in, verdicts out.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

# -- req 007: the closed list. Order is the order of the counts in a result.
STATUSES: tuple[str, ...] = (
    "verified",
    "wrong_line",
    "wrong_file",
    "removed_line",
    "not_in_diff",
    "outside_diff",
    "not_shown",
    "no_quote",
    "malformed",
)

# -- req 012: a quote with fewer non-space characters than this is no quote.
# -- A lone "}" is on a hundred lines; matching it proves nothing.
MIN_QUOTE_CHARS = 4

# -- req 014: the ONE description of the format. The review prompt sends this
# -- text; the parser's tests read the example out of it.
FINDINGS_INSTRUCTION = """\
Return your findings as ONE fenced json block, the last thing in your answer:

```json
{
  "findings": [
    {
      "file": "src/app.py",
      "line": 42,
      "quote": "    total = compute_total(data)",
      "severity": "HIGH",
      "claim": "compute_total raises on an empty list and nothing here catches it"
    }
  ]
}
```

Rules for every finding:
- "file" is the path as the diff names it.
- "line" is the line number in the NEW version of the file.
- "quote" is the full text of that ONE line, copied from the diff, not retyped
  and not shortened. It is checked against the diff by a program.
- "severity" is HIGH, MEDIUM or LOW.
- "claim" says what breaks and what triggers it.
- If you found nothing, return the block with an empty "findings" list.
"""

# -- At most 18 digits per number: a longer run is not a line number, and
# -- Python refuses to convert a very long one (ValueError, not ours).
_HUNK_HEADER = re.compile(r"^@@ -(\d{1,18})(?:,(\d{1,18}))? \+(\d{1,18})(?:,(\d{1,18}))? @@")
_FENCE = "```"
_JSON_FENCE = "```json"
_DEV_NULL = "/dev/null"
_SIDES = ("a/", "b/")
# -- header lines that say a file changed without showing any of its lines
_MODE_LINES = ("old mode ", "new mode ", "new file mode ", "deleted file mode ")
_MOVED_TO = ("rename to ", "copy to ")
_HUNK_MARKS = ("+", "-", " ")
_OCTAL = "01234567"
# -- The escapes git uses inside a quoted path: the letter after the backslash,
# -- and the byte it stands for, position by position. Fixed by git, not config.
_C_ESCAPE_LETTERS = 'abtnvfr"\\'
_C_ESCAPE_BYTES = b'\a\b\t\n\v\f\r"\\'


class DiffParseError(ValueError):
    """The text is not a unified diff this module can read — req 003."""


@dataclass
class DiffFile:
    """One file of a diff — req 001."""

    path: str
    new_lines: dict[int, str] = field(default_factory=dict)  # -- new-side number → text (added + context)
    added: set[int] = field(default_factory=set)  # -- the new-side numbers that are added lines
    removed: dict[int, str] = field(default_factory=dict)  # -- old-side number → text
    binary: bool = False  # -- changed, but the diff shows no lines of it


@dataclass
class ParsedDiff:
    """A whole diff: path → DiffFile, in the order the diff lists them."""

    files: dict[str, DiffFile] = field(default_factory=dict)


@dataclass(frozen=True)
class Finding:
    """One thing a reviewer said — req 004."""

    file: str
    line: int
    quote: str
    severity: str = ""
    claim: str = ""
    malformed: bool = False


@dataclass
class ParsedFindings:
    """What was read from a reviewer's answer — req 005.

    `parsed` False means no findings block could be read. That is a different
    fact from a block with an empty list, and the two are kept apart.
    """

    parsed: bool
    findings: list[Finding] = field(default_factory=list)


@dataclass
class CheckedFinding:
    """A finding and what the diff says about it — req 007."""

    finding: Finding
    status: str
    found_at: list[int] = field(default_factory=list)  # -- wrong_line: where the quote really is
    found_in: list[str] = field(default_factory=list)  # -- other files whose new side holds the quote


@dataclass
class CheckResult:
    """Every finding, checked — req 013. Nothing is left out."""

    checked: list[CheckedFinding] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=lambda: dict.fromkeys(STATUSES, 0))

    def by_status(self, status: str) -> list[CheckedFinding]:
        """The findings that got one status, in the order they were given."""
        return [c for c in self.checked if c.status == status]


# -- ──────────────────────────────────────────────────────────────
# --  The diff parser — req 001-003
# -- ──────────────────────────────────────────────────────────────


def _unquote_c(text: str) -> str:
    """Undo git's C-style quoting of a path: letter escapes, and octal bytes read as UTF-8."""
    out = bytearray()
    index = 0
    while index < len(text):
        char = text[index]
        following = text[index + 1 : index + 2]
        octal = text[index + 1 : index + 4]
        if char != "\\":
            out += char.encode("utf-8", errors="replace")
            index += 1
        elif following and following in _C_ESCAPE_LETTERS:
            out.append(_C_ESCAPE_BYTES[_C_ESCAPE_LETTERS.index(following)])
            index += 2
        elif len(octal) == 3 and all(c in _OCTAL for c in octal):
            out.append(int(octal, 8) & 0xFF)
            index += 4
        else:
            out += b"\\"
            index += 1
    return out.decode("utf-8", errors="replace")


def _quoted_end(text: str) -> int:
    """Where the C-quoted path that starts at text[0] closes. -1 when it never does."""
    index = 1
    while index < len(text):
        if text[index] == "\\":
            index += 2
        elif text[index] == '"':
            return index
        else:
            index += 1
    return -1


def _decode_path(raw: str) -> str:
    """A path as git writes it → its real text. Whatever follows a closing quote is dropped.

    Nothing is trimmed: a file name may start or end with a space.
    """
    end = _quoted_end(raw) if raw.startswith('"') else -1
    return _unquote_c(raw[1:end]) if end > 0 else raw


def _without_side(path: str) -> str:
    """Drop the a/ or b/ a ---/+++ header puts in front of a path."""
    if path == _DEV_NULL:
        return _DEV_NULL
    return path[2:] if path[:2] in _SIDES else path


def _header_path(line: str) -> str:
    """The path from a `--- a/x` or `+++ b/x` line. A tab starts an optional timestamp."""
    rest = line[4:]
    return _without_side(_decode_path(rest if rest.startswith('"') else rest.split("\t", 1)[0]))


def _same_on_both_sides(text: str, joiner: str) -> str:
    """P when text is exactly `a/P<joiner>b/P`, else empty.

    Cutting at the first ` b/` is wrong for a path like `dir b/file`. When
    both sides name the same file, the two halves have the same length, and
    that is the only split that needs no guessing.
    """
    size = len(text) - len(joiner) - 4
    if size <= 0 or size % 2:
        return ""
    name = text[2 : 2 + size // 2]
    return name if text == f"a/{name}{joiner}b/{name}" else ""


def _git_line_name(line: str) -> str:
    """The file a `diff --git a/x b/x` line names. Empty for a rename or copy.

    A rename or copy says its names on its own `rename to` / `copy to` line.
    """
    rest = line[len("diff --git ") :]
    if not rest.startswith('"'):
        return _same_on_both_sides(rest, " ")
    end = _quoted_end(rest)
    old = _without_side(_decode_path(rest))
    new = _without_side(_decode_path(rest[end + 2 :])) if end > 0 else ""
    return new if old == new else ""


def _binary_notice_name(line: str) -> str:
    """The file a `Binary files X and Y differ` line names. Empty when it cannot be told.

    git writes `a/X and b/Y`. Plain `diff -u` writes the two paths bare.
    Either side can be /dev/null. The new side names the file, unless the
    file was deleted.
    """
    if not (line.startswith("Binary files ") and line.endswith(" differ")):
        return ""
    body, joiner = line[len("Binary files ") : -len(" differ")], " and "
    same = _same_on_both_sides(body, joiner)
    half = body[: (len(body) - len(joiner)) // 2]
    if same or (half and body == f"{half}{joiner}{half}"):
        return same or half  # -- one name on both sides: safe even if the name holds " and "
    if body.count(joiner) != 1:
        return ""  # -- a name holds " and ": no way to tell where one path ends
    old, new = body.split(joiner)
    git_style = (old.startswith("a/") or old == _DEV_NULL) and (new.startswith("b/") or new == _DEV_NULL)
    name = old if new == _DEV_NULL else new
    return name[2:] if git_style else name


class _DiffReader:
    """Walks a unified diff line by line. Holds the state between lines."""

    def __init__(self) -> None:
        self.parsed = ParsedDiff()
        self.current: DiffFile | None = None
        self.git_name = ""  # -- from the last `diff --git` line, for a file with no ---/+++ pair
        self.after_hunk = False  # -- a hunk of the current file has been read to its end
        self.last_named: DiffFile | None = None  # -- the file this `diff --git` block has named so far
        self.old_no = 0
        self.new_no = 0
        self.old_left = 0  # -- old-side lines this hunk still owes
        self.new_left = 0  # -- new-side lines this hunk still owes

    def in_hunk(self) -> bool:
        """True while the current hunk still owes lines, by its header's counts."""
        return self.old_left > 0 or self.new_left > 0

    def _file(self, path: str) -> DiffFile:
        self.last_named = self.parsed.files.setdefault(path, DiffFile(path=path))
        return self.last_named

    def hunk_line(self, line: str, number: int) -> None:
        """One line of a hunk body. The counts from the header say when it ends."""
        current = self.current
        if current is None:  # pragma: no cover -- start_hunk refuses a hunk with no file
            raise DiffParseError(f"line {number}: hunk content with no file")
        if line.startswith("\\"):
            return  # -- "\ No newline at end of file": not content (req 002)
        mark, text = line[:1], line[1:]
        if mark in (" ", ""):  # -- "" is a blank context line whose space was trimmed
            current.new_lines[self.new_no] = text
            self.old_no += 1
            self.new_no += 1
            self.old_left -= 1
            self.new_left -= 1
        elif mark == "+":
            current.new_lines[self.new_no] = text
            current.added.add(self.new_no)
            self.new_no += 1
            self.new_left -= 1
        elif mark == "-":
            current.removed[self.old_no] = text
            self.old_no += 1
            self.old_left -= 1
        else:
            raise DiffParseError(f"line {number}: not a diff line inside a hunk: {line[:60]!r}")
        if self.old_left < 0 or self.new_left < 0:
            raise DiffParseError(f"line {number}: hunk has more lines than its header says")

    def start_hunk(self, line: str, number: int) -> None:
        """Read an `@@ -a,b +c,d @@` header. A missing count means one line."""
        match = _HUNK_HEADER.match(line)
        if match is None:
            raise DiffParseError(f"line {number}: unreadable hunk header: {line[:60]!r}")
        if self.current is None:
            raise DiffParseError(f"line {number}: a hunk before any file header")
        self.old_no = int(match.group(1))
        self.old_left = int(match.group(2)) if match.group(2) is not None else 1
        self.new_no = int(match.group(3))
        self.new_left = int(match.group(4)) if match.group(4) is not None else 1
        self.after_hunk = True

    def _binary_notice(self, line: str) -> None:
        """A changed binary file: in the diff, with no lines to show — req 002."""
        name = self.git_name or _binary_notice_name(line)
        # -- with no name of its own, the notice is about the file a rename or copy line just named
        target = self._file(name) if name else self.last_named
        if target is not None:
            target.binary = True

    def _after_a_full_hunk(self, line: str, number: int) -> None:
        """A +, - or context line after a hunk has all the lines its header promised."""
        if line == "-- ":
            # -- the signature line that ends a `git format-patch` mail: the patch is over.
            # -- Exactly `-- ` with its space. A bare `--` is a surplus removed line.
            self.current = None
            self.after_hunk = False
            return
        raise DiffParseError(f"line {number}: hunk has more lines than its header says: {line[:60]!r}")

    def outside_hunk(self, line: str, next_line: str, number: int) -> None:
        """A line between hunks: a file header, a hunk header, or something to skip."""
        if line.startswith("diff --git "):
            self.current = None
            self.last_named = None
            self.after_hunk = False
            self.git_name = _git_line_name(line)
        elif line.startswith("--- ") and next_line.startswith("+++ "):
            old_path, new_path = _header_path(line), _header_path(next_line)
            # -- a deleted file is known by its old name; everything else by its new one
            self.current = self._file(old_path if new_path == _DEV_NULL else new_path)
            self.after_hunk = False
        elif line.startswith(_MOVED_TO):
            # -- a rename or copy, perhaps with no hunks. This is a real path: no a/ or b/ to drop
            self._file(_decode_path(line.split(" to ", 1)[1]))
        elif line.startswith(_MODE_LINES):
            if self.git_name:
                self._file(self.git_name)  # -- changed, even if no line of it is shown
        elif line.startswith("Binary files ") or line == "GIT binary patch":
            self._binary_notice(line)
        elif line.startswith("@@"):
            self.start_hunk(line, number)
        elif self.after_hunk and line.startswith(_HUNK_MARKS):
            self._after_a_full_hunk(line, number)
        # -- anything else (index, similarity, text before the first file)
        # -- carries no line content: skipped (req 002)


def parse_diff(diff_text: str) -> ParsedDiff:
    """Read a unified diff into files and numbered lines — req 001-003.

    Raises DiffParseError for a hunk with no file, an unreadable hunk header,
    or a hunk that ends before its header says it should (a cut-off diff). It
    never returns an empty result for text it could not read.
    """
    reader = _DiffReader()
    lines = [raw.rstrip("\r") for raw in diff_text.split("\n")]
    if lines[-1] == "":
        lines.pop()  # -- the text's final newline ends the last line. It is not one more blank line
    lines += ["", ""]  # -- so the two lines after any line can always be looked at
    for index in range(len(lines) - 2):
        line, next_line, third = lines[index], lines[index + 1], lines[index + 2]
        if not reader.in_hunk():
            reader.outside_hunk(line, next_line, index + 1)
        elif line.startswith("--- ") and next_line.startswith("+++ ") and third.startswith("@@ -"):
            # -- the next file's header, while this hunk still owes lines. Read
            # -- as body, those two lines would be counted as this file's text.
            raise DiffParseError(f"line {index + 1}: a new file starts in the middle of a hunk (cut off?)")
        else:
            reader.hunk_line(line, index + 1)
    if reader.in_hunk():
        raise DiffParseError("the diff ends in the middle of a hunk (cut off?)")
    return reader.parsed


# -- ──────────────────────────────────────────────────────────────
# --  Reading the reviewer's answer — req 004-006
# -- ──────────────────────────────────────────────────────────────


def _to_finding(entry: Any) -> Finding:
    """One entry of the findings list. A broken one is kept and marked — req 006."""
    if not isinstance(entry, dict):
        return Finding(file="", line=0, quote="", claim=str(entry)[:200], malformed=True)
    file, line, quote = entry.get("file"), entry.get("line"), entry.get("quote")
    severity, claim = str(entry.get("severity") or ""), str(entry.get("claim") or "")
    # -- bool is an int in Python. True is not a line number.
    line_ok = isinstance(line, int) and not isinstance(line, bool)
    if isinstance(file, str) and isinstance(quote, str) and isinstance(line, int) and line_ok:
        return Finding(file=file, line=line, quote=quote, severity=severity, claim=claim)
    return Finding(
        file=file if isinstance(file, str) else "",
        line=line if isinstance(line, int) and line_ok else 0,
        quote=quote if isinstance(quote, str) else "",
        severity=severity,
        claim=claim,
        malformed=True,
    )


def parse_findings(answer_text: str) -> ParsedFindings:
    """Read the findings out of a reviewer's answer — req 004-006.

    The answer is the LAST fenced json block, and only that one. If it is not
    closed, is not JSON, or is not an object with a `findings` list, nothing
    was read. There is no falling back to an earlier block: that turned a
    broken review into "the reviewer found nothing".
    """
    # -- A fence is a line of its own. Backticks inside a JSON string (a quote
    # -- of code that holds a fence) are text, and ```jsonl is not ```json.
    lines = [line.strip() for line in (answer_text or "").split("\n")]
    openers = [index for index, line in enumerate(lines) if line.lower() == _JSON_FENCE]
    if not openers:
        return ParsedFindings(parsed=False)
    start = openers[-1] + 1
    closer = next((index for index in range(start, len(lines)) if lines[index] == _FENCE), -1)
    if closer < 0:
        return ParsedFindings(parsed=False)
    try:
        data = json.loads("\n".join(lines[start:closer]))
    except ValueError:
        return ParsedFindings(parsed=False)
    if isinstance(data, dict) and isinstance(data.get("findings"), list):
        return ParsedFindings(parsed=True, findings=[_to_finding(e) for e in data["findings"]])
    return ParsedFindings(parsed=False)


# -- ──────────────────────────────────────────────────────────────
# --  The check — req 007-013, 015
# -- ──────────────────────────────────────────────────────────────


def _quote_forms(quote: str) -> list[str]:
    """The texts a quote may match, strongest first — req 008.

    First the quote with edge whitespace removed. Then, when it starts with a
    `+` or `-` the reviewer may have copied from the diff, the same without
    that one character. The weaker form is used only when the exact one
    matches nothing anywhere in the diff: a real line can start with `-`.
    """
    exact = quote.strip()
    forms = [exact]
    if exact[:1] in ("+", "-"):
        forms.append(exact[1:].strip())
    return forms


def _resolve_file(name: str, diff: ParsedDiff) -> str:
    """The diff's own name for a file a reviewer named — tolerates ./ and a copied a/ or b/.

    The name exactly as given wins. Nothing is trimmed: a padded name is a
    different name, and matching it to a real file would check the wrong one.
    """
    if name in diff.files:
        return name
    path = name
    while path.startswith("./"):
        path = path[2:]
    if path not in diff.files and path[:2] in ("a/", "b/") and path[2:] in diff.files:
        return path[2:]
    return path


def _lines_matching(lines: dict[int, str], form: str) -> list[int]:
    return sorted(number for number, text in lines.items() if text.strip() == form)


def _files_holding(diff: ParsedDiff, form: str, skip: str) -> list[str]:
    return [path for path, f in diff.files.items() if path != skip and _lines_matching(f.new_lines, form)]


def _removed_anywhere(diff: ParsedDiff, form: str) -> bool:
    return any(_lines_matching(f.removed, form) for f in diff.files.values())


def _in_named_file(finding: Finding, target: DiffFile, form: str) -> CheckedFinding | None:
    """What the NAMED file says about one form of the quote. None when it says nothing."""
    if finding.line in target.new_lines and target.new_lines[finding.line].strip() == form:
        return CheckedFinding(finding, "verified")
    at = _lines_matching(target.new_lines, form)
    if at:
        return CheckedFinding(finding, "wrong_line", found_at=at)
    if _lines_matching(target.removed, form):
        return CheckedFinding(finding, "removed_line")
    return None


def _check_one(finding: Finding, diff: ParsedDiff) -> CheckedFinding:
    """Give one finding its one status. The order below IS the rule — req 007."""
    if finding.malformed:
        return CheckedFinding(finding, "malformed")
    forms = _quote_forms(finding.quote)
    if len("".join(forms[0].split())) < MIN_QUOTE_CHARS:
        return CheckedFinding(finding, "no_quote")  # -- before `verified`: a tiny quote proves nothing

    path = _resolve_file(finding.file, diff)
    target = diff.files.get(path)
    if target is None:
        # -- req 011: a file the change never touched cannot be checked from
        # -- the diff. The same text existing in a changed file does not make
        # -- the name wrong, so that is passed on as a hint, not a verdict.
        hint = [p for p in diff.files if any(_lines_matching(diff.files[p].new_lines, form) for form in forms)]
        return CheckedFinding(finding, "outside_diff", found_in=hint)

    # -- req 015: is the cited line one the diff actually shows?
    shown = finding.line in target.new_lines
    for form in forms:
        in_named = _in_named_file(finding, target, form)
        if in_named is not None:
            return in_named
        others = _files_holding(diff, form, skip=path)
        if others:
            return CheckedFinding(finding, "wrong_file" if shown else "not_shown", found_in=others)
        if _removed_anywhere(diff, form):
            break  # -- this exact text is real (removed elsewhere): do not try a weaker form
    return CheckedFinding(finding, "not_in_diff" if shown else "not_shown")


def check_findings(findings: list[Finding], diff: ParsedDiff) -> CheckResult:
    """Check every finding against the diff — req 007-013. None is dropped."""
    result = CheckResult()
    for finding in findings:
        checked = _check_one(finding, diff)
        result.checked.append(checked)
        result.counts[checked.status] += 1
    return result


# -- sig: mgh-6201.cd.bd955f.d511.09a733
