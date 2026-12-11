---
name: prov-analysis
description: Analyze the Flowcept provenance captured for AI coding and agent sessions - what happened, why tools failed, where time and tokens went, how runs compare, how agent work links across frameworks. Use when the user asks what happened in a session, why things failed, how much a run cost, wants runs compared, or wants agent behavior explained.
---

# Provenance analysis

The `flowcept` plugin captures sessions; this skill turns the captured
provenance into answers. For where records come from and what each record type
means, see the companion `session-provenance` skill
(`plugins/flowcept/skills/session-provenance/SKILL.md`) — this skill does not
repeat that; it is about *analysis*.

## Prefer the MCP tools

When this plugin is installed, the `flowcept-provenance` MCP server exposes the
provenance directly as tools. Reach for these first — they handle buffer
discovery, session matching by id prefix, and cross-session aggregation for
you:

| tool | use it for |
|---|---|
| `list_sessions` | "what sessions do I have" — id, harness, status, timing, per-session totals |
| `get_session` | one session's full activity: turns, tool calls, subagents, in order |
| `search_tool_calls` | "what has been failing", "when did I last touch X" — filter by tool, status `ERROR`, or input substring |
| `session_stats` | tool mix, failure rates, total time per tool, slowest calls |
| `generate_report` | a markdown workflow card when the user wants a document, not an answer |
| `analyze_session` | a structured analysis of one session (turn flow, hotspots, anomalies) |
| `analyze_errors` | failure clustering: which tools fail, on what inputs, how often |
| `find_slowest` | latency ranking across turns and tool calls |
| `cross_links` | edges that cross framework boundaries (source agent, campaign joins) |

The last four are backed by the pure analysis functions in
`src/flowcept/agents/prov_analysis/` — the same logic the CLI and the
Flowcept agent MCP server use, so answers stay consistent across surfaces.

## Fall back to the buffers

Everything the tools read is plain JSONL under
`${FLOWCEPT_HARNESS_HOME:-~/.flowcept/harness}/buffers/*.jsonl`, one file per
session, named by workflow id. When the MCP server is unavailable, read them
directly. Record types, condensed (full table in the `session-provenance`
skill):

| type | meaning | analysis-relevant fields |
|---|---|---|
| `workflow` (`agent_session` / `subagent_session`) | a session or subagent run | `status`, `generated.{turns,tool_calls,tool_errors,subagents}`, `started_at`/`ended_at` |
| `task` (`ai_model_invocation`) | one turn or model call | `custom_metadata.llm_usage` (tokens → cost), `custom_metadata.tool_task_ids` |
| `task` (`agent_tool`) | one tool call | `activity_id`, `status`, `stderr`, `ended_at - started_at`, `parent_task_id` |
| `task` (`harness_event`) | compaction, notification | `used.trigger` |

Standard angles, all computable in a few lines of stdlib Python:

- **What failed and why**: `subtype == "agent_tool" and status == "ERROR"`,
  group by `activity_id`, read `stderr` and `used` for the pattern.
- **Where the time went**: `ended_at - started_at` per task, ranked; compare
  turn elapsed vs the sum of its tools to find model-side latency.
- **What it cost**: sum `custom_metadata.llm_usage` token counts over
  `ai_model_invocation` tasks; report tokens, and multiply by the model's
  published rates only if the user supplies or confirms them.
- **Compare runs**: compute the same aggregates per buffer file and diff —
  tool mix, error rate, turn count, wall time. Buffers are independent files,
  so a comparison is two passes, not a join
  (`flowcept-harness analyze --compare A B` prints exactly this per activity).
- **Agent behavior**: subagent fan-out via `parent_workflow_id`; a subagent's
  tool calls carry the *subagent's* `workflow_id`, so attribute work
  accordingly.

## CLI equivalents

For a terminal-shaped answer or a saved document:

```bash
flowcept-harness sessions            # list sessions
flowcept-harness show                # one session, turn by turn
flowcept-harness report -o card.md   # workflow card (also: --input <buffer>, --type, --format)
flowcept-harness analyze <session>   # structured analysis (--errors, --slowest N, --links)
flowcept-harness analyze --compare <a> <b>   # per-activity deltas between two sessions
```

`report` and the MCP `generate_report` need flowcept importable; if it is not,
say so and analyze the JSONL directly — capture never required it.

With `FLOWCEPT_HARNESS_AUTOREPORT=1`, the plugin already writes a card per
session to `$FLOWCEPT_HARNESS_HOME/reports/` on SessionEnd — check there before
regenerating.

## Cross-framework linkage

Coding-session provenance is only one source. The framework plugins (Academy,
LangGraph, CrewAI, AutoGen — see `src/flowcept/agents/README.md`) emit records
that join with it two ways:

- **`campaign_id`**: every record in one campaign carries the same
  `campaign_id`, whether it came from a Claude Code session or a LangGraph run
  started under `from_academy_plugin()`. Joining on it retrieves the full
  cross-framework trace; harness capture derives it per project by default
  (`FLOWCEPT_HARNESS_CAMPAIGN_SCOPE`).
- **`source_agent_id`**: when one system's agent launches another system's
  work, the child records the parent's task id here, giving an explicit
  parent-child edge across the boundary. Framework plugins store it under
  `custom_metadata`; harness capture stamps it top-level on turn/tool/LLM
  tasks when given a framework id (the `flowcept_source_agent_id` payload key,
  `FLOWCEPT_HARNESS_SOURCE_AGENT_ID` env var, or a `SessionTracer` argument).
  The MCP `cross_links` tool walks both kinds of edge.

So "which agent caused this expensive model call" is: find the call's
workflow, follow `source_agent_id` up, group by `campaign_id` across sources.

## Caveats

- A `RUNNING` workflow record means live or abnormally ended — never report it
  as failed, and expect the current session's own buffer to be mid-write.
- Buffers are redacted and file bodies are hash + preview: cost and timing are
  exact, transcripts are not.
- Durations are wall time observed by hooks; a hook cannot see queueing inside
  the harness, so treat sub-second differences as noise.
