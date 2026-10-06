# Rondo

Rondo is a Python CLI, library and MCP server for calling AI models from
scripts. You can set it to check the result itself and have a model from a
different company review it.

I built it on my own time, for my own work. I use it every day from Claude
Code through its MCP server, and from the command line.

Version 0.7. MIT license. The CLI and MCP surface it promises not to break
is listed in `docs/API-STABILITY.md`.

## What It Does

- **One way to reach many models.** Claude (through the Claude Code CLI or
  the Anthropic API), Gemini, Grok, Mistral, OpenAI, and local models
  through Ollama.
- **Checks you set up run in code, not in the model.** A workflow can run a
  test or compare a file hash before it accepts a result. A model saying
  "passed" is not the gate.
- **A second vendor can review it.** The model that wrote the code does not
  have to be the one that approves it. A model from another company reads
  the result, and where they disagree is where you look first.
- **Runs are logged.** Cost, retries, provider errors and review results go
  to a JSONL audit trail.

```
accept = rondo_verifies(work) AND a DIFFERENT vendor agrees
```

See it run: `examples/api/controlled_review_loop.py`. Claude writes the
code, Gemini and Grok review it, and they catch a bug that passes its own
tests.

## Why

A lot of AI use is still done by hand. Ask, copy the answer, ask again, lose
the context, start over.

Rondo turns that into a script. Define the steps, ask for a JSON shape,
branch on its fields, retry what failed, compare runs.

## What It Is Not

Not a chatbot framework. Not a general agent platform. It does not try to
replace LangChain or DSPy. It sends prompts, checks what comes back, and
gives you results you can script against.

---

## Start

Needs Python 3.12 or newer.

```bash
git clone https://github.com/mark-hubers/rondo.git
cd rondo
pip install -e .
rondo doctor
```

Set a key for each provider you want to use. You only need one.

| Provider | Variable | Model prefix |
|---|---|---|
| Anthropic API | `ANTHROPIC_API_KEY` | `anthropic:` |
| Gemini | `GEMINI_API_KEY` | `gemini:` |
| OpenAI | `OPENAI_API_KEY` | `openai:` |
| Grok | `XAI_API_KEY` | `grok:` |
| Mistral | `MISTRAL_API_KEY` | `mistral:` |
| Ollama (local) | none. `OLLAMA_HOST` if it is not on localhost | `local:` |

With no `--model`, Rondo runs the prompt through the Claude Code CLI.

Run a prompt. Options go after the prompt:

```bash
rondo "Name the top 2 risks of running a database on a single server. One short line each." --model gemini:gemini-flash-latest
```

You get JSON back. This is a real run:

```json
{
  "passed": true,
  "confidence": 0.99,
  "result": "1. Single point of failure: Hardware or OS crash results in total system downtime.\n2. Scalability bottleneck: Capacity and performance are strictly limited by single-machine hardware resources.",
  "issues": [],
  "suggestions": [],
  "_json_valid": true,
  "_fields_complete": true
}
```

(Trimmed. The full reply also carries `metadata` and `_meta`.)

### Add it to Claude Code (MCP)

```bash
claude mcp add rondo -- rondo mcp
```

Then the `rondo_*` tools are there in Claude Code.

More setup: `docs/GETTING-STARTED.md`. Short guided tour:
`docs/GETTING-STARTED-WOW.md`.

---

## Three Ways To Use Rondo

### 1) MCP (Claude Code)

The tools I use most:
- `rondo_run`
- `rondo_multi_review`
- `rondo_review_file`
- `rondo_cloud`
- `rondo_run_status`
- `rondo_retry`
- `rondo_diff`

Start here: `examples/mcp/README.md` (13 MCP examples).

### 2) CLI (scripts, CI, terminal)

```bash
rondo "summarize this architecture"
rondo run examples/rounds/01-simple-review.yaml
rondo review src/rondo/mcp_dispatch.py --providers gemini,grok --tier default
```

Start here: `examples/cli/README.md`.

### 3) Python API

```python
from rondo.mcp_dispatch import rondo_run_file

result_json = rondo_run_file(
    prompt="Return JSON: {\"summary\": \"...\"} for this module",
    model="sonnet",
    execution="subprocess",
    dry_run=False,
)
```

It returns a JSON string. Start here: `examples/api/README.md`.

**Full example index:** `examples/INDEX.md` (all 102 examples mapped by
mode, provider and use case).

---

## More Commands

```bash
rondo pipeline build.yaml --plan        # prompt pipeline: declared steps, typed outputs,
                                        # a hard budget. Plan for free, then apply.
                                        # It can drive Claude Code one checked step at
                                        # a time (docs/PROMPT-CODING.md)
rondo matrix run exp.yaml --dry-run     # model x effort x context experiment grids,
                                        # budgeted and resumable
rondo providers --refresh --drift       # spot retired models before a call fails
rondo providers --scores                # how each model did over the last 7 days
rondo retryq list                       # failed calls waiting for retry
rondo metrics                           # 7 and 30 day success rate
```

Extended-thinking models get their thinking and output settings handled for
you, and long answers are streamed with a watchdog, so a model can think for
many minutes without the call timing out. A provider's error message goes
into the audit trail with the failure.

**Examples are the docs.** There are 102 real, runnable files under
`examples/`. `examples/generate_index.py --check` keeps the count honest,
`examples/verify-examples.sh` smoke-checks them, and the API examples run in
the test suite (`tests/integration/test_api_examples.py`).

---

## Execution Modes

Two settings decide how a call runs:
- `execution` = **how** the work runs.
- `model` = **where** it goes.

| You want... | Use this | You get back... |
|---|---|---|
| Run it inside your current Claude Code session (MCP) | `execution="inline"` | Results. Add `plan_only=true` to get the plan instead |
| Run it in a separate Rondo process | `execution="subprocess"` | Results |
| Have Claude Code start an agent for it | `execution="agent"` | A plan your host uses to start the agent |
| Call a provider's HTTP API directly | `model="provider:model"` | Results from that provider |
| Use the default | `execution=""` | MCP runs inline. Python and CLI run as a subprocess |

A model with a provider prefix (for example `gemini:...`) always goes to that
provider's API, whatever `execution` says.

The full table, including `plan_only` and the agent host example, is in
`docs/RONDO-REFERENCE.md`.

### Two dispatch paths

Some features only exist on one path:

| Capability | API path (`provider:model`) | Subprocess path (Claude Code CLI) |
|---|---|---|
| Many providers (Anthropic, Gemini, OpenAI, Grok, Mistral, local) | ✓ | Claude only |
| Experiment grids and judge scoring | ✓ | not yet |
| Streaming, thinking effort, reconnect | ✓ | n/a (the CLI handles its own session) |
| Model check (`models --verify`) | ✓ | — |
| Model can use tools and read files itself | — (text in, text out) | ✓ |
| Audit trail, retry queue, budgets | ✓ | ✓ |

---

## Why It's Built This Way

Rondo was built by Mark Hubers, who is legally blind and deaf (Usher
Syndrome Type 2: a 5-10 degree window of central vision, and hearing that
works in quiet rooms only). That isn't a footnote. It's the design spec.

When you can't glance at a screen to check what happened, the software has
to show you what happened:

- **Terminal first, no GUI surprises.** An unexpected window is an
  invisible window.
- **Loud `-PASS-` / `-ERROR-` / `-WARNING-` prefixes, high contrast.**
  Built for narrow-field scanning. Useful to everyone at 2 AM.
- **Keep the record.** You can't visually re-scan a wall of scrollback. The
  JSONL trail has to be the memory.
- **Failures say what failed.** Errors come back in the same structured
  shape as results, partial results are kept, and the tests are
  mutation-tested. When one AI checks another, code decides who is right.

The limits made the design stricter. The strictness is what makes it
dependable for anyone else.

---

## Where To Start

**New to Rondo?** `docs/GOLDEN-FIVE.md`. Five commands in order: doctor, one
JSON prompt, a round file, a judged experiment, the fleet view.

**Already in Claude Code?** Run these in order. They go from one prompt to a
full workflow with retries:
1. `examples/mcp/01-inline-host-plan.md`
2. `examples/mcp/03-subprocess-fresh-session.md`
3. `examples/mcp/05-background-polling.md`
4. `examples/mcp/06-multi-provider-review.md`
5. `examples/mcp/11-retry-failed-dispatch.md`

**Reference:**
- Prompt pipelines: `docs/PROMPT-CODING.md`
- Full reference: `docs/RONDO-REFERENCE.md`
- Error and result shape: `docs/ERROR-ENVELOPE-CONTRACT.md`
- Recipes: `docs/COOKBOOK.md`
- Fast path: `docs/GOLDEN-PATH.md`
- Try it now: `TRY.md`
