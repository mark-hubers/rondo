# Rondo-REQ-120: Checked Findings

*A review finding must quote the change it is about. Rondo checks the quote
against the diff with plain code. A finding that points at text that is not
there is set aside, in the open, and counted.*

**Product:** Rondo
**Category:** REQ
**Created:** 2026-12-03 | **Status:** Part A reqs 001-015 BUILT on branch `feature/verified-findings`, not merged. Part B reqs 020-028 PROPOSED, not built, open questions in section 5
**Classification:** open
**Version:** 0.5
**Owner:** Mark G. Hubers
**Depends on:** REQ-109 (provider adapters), REQ-118 (cross-vendor jury), REQ-112 (error envelope), STD-114 (sanitize)
**Author:** Mark Hubers — HubersTech

---

## 1. Purpose

A model reviewing a change can name a line that does not exist, or describe
code that is not in the change. A person then spends time finding out the
finding was about nothing. Asking the model to be careful does not fix this.

This spec moves the check out of the model. The reviewer must return each
finding with the file, the line number, and the exact text of the line. Rondo
then looks for that text in the diff. No model is involved in the check.

It is the same idea as REQ-115 (the model reports, Rondo verifies), applied to
what a reviewer says rather than what a worker did.

Where this came from: 2026-12-03, two models reviewed one change over three
rounds. Every finding was checked by hand, by writing a failing test for it.
Most were real. The hand check of "is this even about a real line" is the part
a machine can do.

## 2. Part A — the checker (pure code, no dispatch)

Module `src/rondo/findings.py`. No network, no subprocess, no model. Text in,
verdicts out. Tests: `tests/unit/test_findings.py`.

### The diff parser

| # | Requirement | Priority | Verification |
|---|-------------|----------|--------------|
| 001 | `parse_diff(diff_text)` reads a unified diff and returns, per file, the lines of the NEW side (each added line and each context line, with its new-side line number) and each removed line with its old-side line number. A file is named by its `+++` header. A deleted file (`+++ /dev/null`) is named by its `---` header. A rename or copy with no content change has neither header and is named by its `rename to` / `copy to` line, taken as a real path (no `a/` or `b/` is removed from it). A file whose only change is its mode (`old mode` / `new mode`) is named by its `diff --git` line. That line is used only when both sides name the same file, because a path can itself contain ` b/`. A `diff --git` line is not required: a plain `---` / `+++` pair starts a file. A header path in double quotes is git's C-style quoting and is decoded (letter escapes, and octal bytes read as UTF-8), with or without a tab and timestamp after it; a leading `a/` or `b/` is removed from a `---` / `+++` path. File names are never trimmed: a name can start with a space. | MUST | Parser tests |
| 002 | Text before the first file is ignored. `\ No newline at end of file` lines are not content. A changed binary file (`Binary files ... differ`, or `GIT binary patch`) IS a file of the diff: it is listed, marked binary, and has no lines. The notice is read in git's form (`a/X and b/Y`) and in plain `diff -u` form (two bare paths); either side may be `/dev/null`; a notice that follows a `rename to` or `copy to` line marks that file. If a notice's two paths differ and one holds the text ` and `, the name cannot be told and the notice is skipped. So is a file with a mode-only change a file of the diff. The `-- ` signature line that ends a `git format-patch` mail ends THAT patch and is not content; a later patch in the same text (a mailed series) is still read. | MUST | Parser edge tests |
| 003 | A diff that cannot be parsed raises `DiffParseError`: a hunk before any file, a hunk header that does not start with `@@ -a,b +c,d @@` (each number at most 18 digits; the `,b` and `,d` are optional and mean 1; text after the second `@@` is allowed and ignored, git puts the enclosing function there), a hunk with more lines than its header says (including `+`, `-` or context lines that follow a hunk that is already full), a new file's `---` / `+++` / `@@` header inside a hunk that still owes lines, or text that ends in the middle of a hunk (a cut-off diff). The text's final newline ends the last line; it is not one more blank context line. No other exception type leaves `parse_diff`. A diff that cannot be parsed is never treated as an empty diff. Empty text is a diff with no files and is not an error. | MUST | Malformed-diff tests |

### Reading the reviewer's answer

| # | Requirement | Priority | Verification |
|---|-------------|----------|--------------|
| 004 | A `Finding` has `file`, `line` (integer), `quote` (the exact text of one line), `severity`, `claim`. `parse_findings(answer_text)` reads them from the LAST fenced block tagged `json` in the answer, and from no other block. A fence is a line of its own: the opener is a line that is exactly three backticks and `json`, in any letter case (so `JSON` counts and `jsonl` is a different tag), the closer is the next line that is exactly three backticks. Backticks inside a JSON string are text. | MUST | Parse tests |
| 005 | If that last block is not closed, is not JSON, or is not an object with a `findings` list, the result is `parsed = False`. There is NO falling back to an earlier block. `parsed = False` is not the same as an empty `findings` list: "the reviewer found nothing" and "Rondo could not read the reviewer" are different facts and stay different. | MUST | `test_no_block_is_not_zero_findings`, `test_a_broken_final_block_does_not_fall_back_to_an_earlier_one` |
| 006 | A finding entry that is missing `file`, `line` or `quote`, or whose `line` is not an integer (`true` and `false` are not integers here), or that is not an object at all, is kept and marked `malformed`. It does not stop the other entries from being read. A missing `severity` or `claim` is an empty string, not a fault: the quote is what gets checked. | MUST | Malformed-entry tests |

### The check

| # | Requirement | Priority | Verification |
|---|-------------|----------|--------------|
| 007 | `check_findings(findings, parsed_diff)` gives each finding exactly ONE status from this closed list: `verified`, `wrong_line`, `wrong_file`, `removed_line`, `not_in_diff`, `outside_diff`, `not_shown`, `no_quote`, `malformed`. Which one is decided by the ORDER in section 2.1, first match wins. The definitions in reqs 008-012 and 015 describe each status; they are not separate rules that could each fire. | MUST | One test per status, plus the order tests |
| 008 | A quote MATCHES a line when the two are equal after leading and trailing whitespace is removed from both. Case and inner spacing must match. The quote is the WHOLE line, not a piece of it. If the quote starts with `+` or `-`, a second, weaker form (that one character removed) is tried, because reviewers copy the marker from the diff. The weaker form is used ONLY when the exact form matches nothing anywhere in the diff, new side or removed: a real line can start with `-`. | MUST | Match-rule tests, `test_a_real_leading_minus_is_not_stripped_into_a_false_verified` |
| 009 | `verified`: the quote matches the named file's new side at the cited line number. `wrong_line`: it matches the named file's new side, at other line numbers; the result carries them. `wrong_file`: the cited line IS shown by the diff, says something else, and the quote matches the new side of other files only; the result carries their names. | MUST | Tests |
| 010 | `removed_line`: the quote matches a line the change REMOVED from the named file, and nothing on that file's new side. A finding about deleted code can be real, so this is its own status. | MUST | Test |
| 011 | `outside_diff`: the named file is not in the diff. A change can break a caller in a file it never touched, so this is UNCHECKED, not false. If the same text happens to be in a changed file, those file names are passed along as a hint and the status stays `outside_diff`: shared text does not prove a wrong file name. The file name is matched exactly as given first; only if that is not a file of the diff is a leading `./`, or an `a/` or `b/` copied from a header, tolerated. Nothing else is: a name padded with a space or a tab is a different name and is `outside_diff`. | MUST | Tests |
| 012 | `no_quote`: after edge whitespace is removed, the quote has fewer than 4 non-space characters. A lone `}` is on a hundred lines and proves nothing. This is decided BEFORE `verified`: such a quote is never verified, even on its own line. `not_in_diff`: the cited line is shown by the diff, says something else, and the quote matches nothing the order in 2.1 looks at. | MUST | Tests |
| 015 | `not_shown`: the named file is in the diff, but the cited line is not in any hunk (or the file is binary, or a pure rename), and the quote matches nothing in the named file. The diff does not show that line, so this is UNCHECKED, not false. If other files' new side holds the quote, their names are passed along as a hint. | MUST | `test_a_line_the_diff_does_not_show_is_unchecked_not_false`, binary and rename tests |
| 013 | The result keeps EVERY finding, in order, each with its status, and a count for every status in the list (zero included). Nothing is deleted. A caller that wants only the checked ones reads the `verified` group. | MUST | `test_nothing_is_silently_dropped` |
| 014 | The module holds the instruction text that tells a reviewer how to return findings (`FINDINGS_INSTRUCTION`). One source for the format, used by the prompt and by the parser's tests: the example inside it must parse. | MUST | `test_the_instruction_text_carries_an_example_that_parses` |

### 2.1 The order (this is the rule)

For one finding, the first line that applies gives the status.

1. The entry is malformed → `malformed`.
2. The quote is too short → `no_quote`.
3. The named file is not in the diff → `outside_diff`.
4. For the exact form of the quote, then (only if step 4 found nothing at all
   for the exact form, including as removed text in any file) the weaker form:
   1. It matches the named file's new side at the cited line → `verified`.
   2. It matches the named file's new side elsewhere → `wrong_line`.
   3. It matches a removed line of the named file → `removed_line`.
   4. It matches the new side of another file → `wrong_file` if the cited
      line is shown, else `not_shown`.
5. Nothing matched. The cited line is shown → `not_in_diff`. It is not shown
   → `not_shown`.

Which statuses mean what to a reader:

| Meaning | Statuses |
|---|---|
| The diff backs the pointer | `verified` |
| The pointer is off, the text is real | `wrong_line`, `wrong_file` |
| The diff cannot tell (never read these as false) | `outside_diff`, `not_shown`, `removed_line` |
| The diff contradicts it | `not_in_diff` |
| Nothing to check | `no_quote`, `malformed` |

## 3. Part B — diff review as a Rondo tool (PROPOSED, not built)

| # | Requirement | Priority | Verification |
|---|-------------|----------|--------------|
| 020 | MCP tool `rondo_review_diff(diff, intent, providers, tier, author, dry_run)`. The caller supplies the diff text. Rondo does not run `git`. | SHOULD | Tool test |
| 021 | The prompt carries the diff, the one-line intent, and the req 014 instruction. It carries nothing about how the author reasoned. | SHOULD | Prompt test |
| 022 | Each provider's answer goes through `parse_findings` and `check_findings` on its own. Results stay per provider. | SHOULD | Per-provider test |
| 023 | The merged view groups findings that cite the same file and line. A group lists EVERY member: which provider, its quote, its claim, its status. No member's text is replaced by another's. | SHOULD | Merge test |
| 024 | A provider whose answer has no readable findings block is reported as `unreadable`, never as "no findings" (req 005). | SHOULD | Test |
| 025 | Read receipt: a random code is placed as the LAST line of the diff payload, and the reviewer is told to return it in a `receipt` field of the findings block. A missing or wrong code marks that provider `receipt_missing`. `unreadable` (req 024) is decided first: with no block there is no receipt to judge. | SHOULD | Receipt test |
| 026 | NEW RULE, not an existing one: when `author` is given, the tool refuses a provider list that contains the author's vendor. Today neither REQ-118 nor `rondo_jury` enforces this; `rondo_jury(artifact, question, jurors)` has no `author` argument, and "a different vendor" is the caller's job. | SHOULD | Refusal test |
| 027 | A size limit on the diff, with a clear refusal above it. The number is NOT set by this spec. See section 5. | SHOULD | Limit test |
| 028 | A diff that `parse_diff` cannot read is refused before any provider is called. | SHOULD | Refusal test |

## 4. Honest limits

- `verified` means the finding points at real text in the change. It does NOT
  mean the claim about that text is true. A reviewer can quote a real line and
  be wrong about what it does. The claim still needs a test or a person.
- A finding about something MISSING (a check that should exist and does not)
  has no line of its own. The reviewer has to quote the nearest line.
- `outside_diff` and `not_shown` findings are often the most valuable ones (a
  broken caller) and are exactly the ones this cannot check.
- A line too short to quote (a lone `}` or `fi`) can never be `verified`
  (req 012). A finding about such a line has to quote a longer neighbour.
- Whitespace-insensitive ends (req 008) mean a finding about trailing
  whitespace itself cannot be told apart from its neighbours.
- The req 025 receipt is a random code. It is not cryptography and it is not
  proof against a reviewer that wants to cheat. For an API provider the diff
  is in the prompt, so the code mostly catches a truncated prompt or a refusal
  that still returns text.
- The line numbering was checked against real files, not only hand-made
  diffs: five real commits of this repo (5ec6188, fdde61e, f178710, 7707e3a,
  fefde5c), 3,990 numbered lines, 0 mismatches. After the parser was made
  stricter it was run again on the last 150 commits: 0 diffs refused, 774
  files, 109,786 numbered lines, 0 mismatches, and 45,190 true quotes of added
  lines all `verified` (2026-12-03). That is one repo and one diff producer
  (`git`). Quoted paths, binary files, mode-only changes, pure renames and
  plain `diff -u` output are covered by hand-made tests only.
- A renamed file is known by its NEW name. A finding that names the old path
  is `outside_diff`: unchecked.
- Combined diffs (a merge, `@@@` headers) are refused with `DiffParseError`.
- The mail signature is exactly `-- `, with its space. A patch pasted through
  something that strips trailing spaces ends in a bare `--` and is refused.
- Plain `diff -u` headers are ambiguous for two kinds of file name, and the
  parser reads them the git way: a name that itself starts with a double quote
  is taken as C-quoted, and a name that holds a tab is cut at the tab (that is
  where `diff -u` puts its timestamp). Found in review round 3, measured with
  real `diff -u` output, not fixed: the header does not carry enough to tell.
- When one text holds two patches that both change the same file (a mailed
  series), the lines are stored by number in one place, so the later patch's
  text replaces the earlier one's at the same line number. A quote of the
  earlier text can come back `not_in_diff`. Check a series one patch at a time.
- Inside a hunk, a removed line `-- x` followed by an added line `++ y` and
  then a new hunk looks exactly like the next file's header. The parser
  refuses that diff rather than guess. Refusing is the safe side.

## 5. Open questions for Mark (Part B waits on these)

1. Should Rondo make the diff itself from a repo path, or only take diff text?
   This draft says text only: no `git` subprocess in Rondo, one less thing to
   get wrong. The `copilot-review --diff` wrapper already makes diffs.
2. The diff size limit (req 027). One outside suggestion was 400 to 600 lines.
   That is a rule of thumb with no measurement behind it for these models.
   UNVERIFIED. Measure before a number goes in.
3. Should unverified findings fail the tool's status, or only be counted?
   This draft only counts them.
4. Req 026 is a new rule. Should `author` be required, or optional? And should
   the same rule go into `rondo_jury`, which does not have it today?

## 6. Change History

| Version | Date | Change |
|---------|------|--------|
| 0.1 | 2026-12-03 | First draft. Part A to be built. Part B proposed |
| 0.5 | 2026-12-03 | Review round 3: no HIGH from either model. One fix: the mail signature is exactly `-- `; a bare `--` after a full hunk raises. Three measured edge cases written into the limits and not fixed (file names starting with a quote or holding a tab in plain `diff -u`; two patches of one series changing the same file) |
| 0.4 | 2026-12-03 | Review round 2 of the built checker. A padded file name is no longer matched to a real file. Plain `diff -u` binary notices, and a binary notice after a rename, are read. An over-long hunk number and a quoted path that is not valid text no longer leak a non-`DiffParseError`. Two reviewer points kept as they were, now stated: a mailed patch series is read patch by patch, and the `json` tag is matched in any case |
| 0.3 | 2026-12-03 | After the same two models reviewed the BUILT checker and ran it. Parser: the final newline is not a blank line; lines after a full hunk raise; a file header inside an unfinished hunk raises; mode-only changes and pure copies are files of the diff; `rename to` keeps a leading `b/` directory; a path containing ` b/` is not cut; quoted paths with a timestamp decode; names are not trimmed. Answer reading: fences are whole lines, `jsonl` is not `json`, backticks inside a string do not end the block. 16 new tests, each failed first |
| 0.2 | 2026-12-03 | After review by two other vendors' models (gpt-6.1-sol, grok-4.7), who both ran the first build. One stated order of checks (2.1) replaces status definitions that overlapped or left gaps. New status `not_shown` (req 015). The weaker quote form no longer turns a quote of removed text into `verified`. No fallback to an earlier json block. Untouched files stay `outside_diff` even when their text exists elsewhere. Binary files, quoted paths, pure renames. Corrected a false claim that `rondo_jury` has an `author` argument. Part A built |
