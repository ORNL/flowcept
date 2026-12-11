---
name: session-provenance
description: Inspect, summarize, or export the Flowcept provenance captured for Claude Code sessions - what tools ran, which subagents were spawned, what failed, how long turns took. Use when the user asks what happened in this or a past session, wants a workflow card or report, or wants to ingest captured provenance into Flowcept.
---

# Session provenance

The `flowcept` plugin records every session as PROV-AGENT provenance in a JSONL
buffer. This skill reads those buffers.

## Where the data is

One buffer per session, named by workflow id:

```
${FLOWCEPT_HARNESS_HOME:-~/.flowcept/harness}/buffers/<workflow_id>.jsonl
```

Session state lives alongside it in `sessions/<workflow_id>.json`, and capture
failures are logged to `harness.log`. Respect `FLOWCEPT_HARNESS_HOME` if set —
never assume the default path.

Find the most recent sessions with:

```bash
ls -t "${FLOWCEPT_HARNESS_HOME:-$HOME/.flowcept/harness}"/buffers/*.jsonl | head
```

## Record shape

Each line is one JSON object with a `type` discriminator.

| type | meaning | key fields |
|---|---|---|
| `workflow` + `subtype: agent_session` | one Claude Code session | `used.cwd`, `used.model`, `generated.{turns,tool_calls,tool_errors,subagents}`, `status` |
| `workflow` + `subtype: subagent_session` | one subagent run | `parent_workflow_id`, `used.agent_type`, `used.prompt`, `generated.response` |
| `agent` | the model behind a session or subagent | `agent_id`, `name` |
| `task` + `subtype: ai_model_invocation` | one turn | `used.prompt`, `generated.response`, `custom_metadata.tool_task_ids` |
| `task` + `subtype: agent_tool` | one tool call | `activity_id` (tool name), `used` (inputs), `generated` (result), `parent_task_id`, `stderr` |
| `task` + `subtype: harness_event` | notification, compaction | `used.trigger` |

Exactly one `workflow` record exists per workflow: it is rewritten on close, so
`status` is `FINISHED`/`ERROR` for completed work and `RUNNING` for a session
still in progress or one whose harness died.

Tool calls made *inside* a subagent carry that subagent's `workflow_id`, not the
session's. Filter on `workflow_id` when the user asks about one or the other.

## Answering questions

For anything ad hoc, read the JSONL directly — it is small and needs no
library:

```bash
python3 - <<'PY'
import json, os, pathlib
home = pathlib.Path(os.environ.get("FLOWCEPT_HARNESS_HOME", pathlib.Path.home() / ".flowcept/harness"))
buf = max(home.glob("buffers/*.jsonl"), key=lambda p: p.stat().st_mtime)
records = [json.loads(l) for l in buf.read_text().splitlines() if l.strip()]
tools = [r for r in records if r.get("subtype") == "agent_tool"]
print(f"{buf.name}: {len(tools)} tool calls")
for r in tools:
    print(f"  {r['activity_id']:12} {r['status']:9} {r.get('stderr') or ''}")
PY
```

Useful angles: slowest tools (`ended_at - started_at`), failures
(`status == "ERROR"`), tool mix by `activity_id`, subagent fan-out
(`parent_workflow_id`), turn cost (`custom_metadata.llm_usage`).

## Reports

Flowcept reads these buffers natively — no conversion:

```bash
flowcept --generate-report --input-path <buffer.jsonl>
```

That yields a workflow card: timings, status counts, slowest activities, and
per-workflow detail. Use it when the user wants a document rather than an
answer. If `flowcept` is not installed, say so and fall back to reading the
JSONL — capture never required it.

## Ingesting

To push a buffer into MongoDB/MQ for cross-session queries:

```bash
flowcept-harness flush --input <buffer.jsonl>
```

This needs a running Flowcept backend. Check with `flowcept-harness status`
before suggesting it.

## Caveats worth stating

- Secrets are redacted and file bodies are stored as hash + preview, so the
  buffer is **not** a transcript. If the user wants exact file contents, point
  them at the session transcript instead.
- A `RUNNING` session record means the session is live or ended abnormally —
  do not report it as failed.
- The current session's own records are being written as you read them; the
  last turn is not closed until it ends.
