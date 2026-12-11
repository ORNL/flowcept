---
name: write-flowcept-plugin
description: Guide for writing a new Flowcept provenance plugin - an agentic-framework plugin, a CLI-harness profile, or in-process capture - with the record model to emit and the tests, examples, and docs this repo requires alongside it. Use when the user wants Flowcept to capture provenance from a framework, coding tool, or agent it does not support yet.
---

# Writing a Flowcept provenance plugin

Everything below is grounded in this repository — read the cited file before
imitating it. Overview of both plugin families:
`src/flowcept/agents/README.md`, `docs/agent_plugins.rst`,
`docs/harness_plugins.rst`.

## 1. Pick the plugin kind

**Does the target have a hook system — can it run a command per lifecycle
event (like Claude Code, Codex CLI, Cursor)?**
→ Write a **CLI-harness profile**: one JSON file, no code. See section 3.

**Is it an agent framework running in your process (like LangGraph, CrewAI,
Academy), with a callback/instrumentation API?**
→ Write an **agentic-framework plugin**: a module under
`src/flowcept/agents/<fw>/<fw>_plugin.py`. See section 2.

**Neither — it is your own agent code, or an SDK with a tracing interface?**
→ Use **in-process capture**: drive `SessionTracer` from
`src/flowcept/agents/harness/tracer.py` yourself (example:
`examples/agents/harness/harness_example.py`), or write a callback handler in
the style of `src/flowcept/agents/langchain/langchain_plugin.py`
(`FlowceptCallbackHandler`). If the target emits OTel GenAI spans, no plugin
is needed at all — point it at the exporter in
`src/flowcept/agents/otel/otel_plugin.py`.

## 2. Agentic-framework plugin

Model it on `src/flowcept/agents/langgraph/langgraph_plugin.py`
(`FlowceptLangGraphPlugin`) end to end. The pieces:

- **Plugin class** with `start()` / `stop()` and context-manager support,
  taking `config: dict`. Do not import the framework at module import time —
  the plugins are duck-typed so installing one never drags in the others.
- **An interceptor** owning a `BaseInterceptor`
  (`flowcept.flowceptor.adapters.base_interceptor`) that emits one
  `WorkflowObject` per top-level run (`send_workflow_message`) and
  `TaskObject` dicts per unit of work (`intercept(task_dict)`), stamping
  `campaign_id`, `workflow_id`, `parent_task_id`, `group_id`, `activity_id`,
  `subtype`, `used`/`generated`, `status`, and telemetry snapshots — see
  `LangGraphInterceptor.intercept_task` for the stamping pattern.
- **Auto-start wiring**: add a `kind` branch to `Flowcept._build_plugin` in
  `src/flowcept/flowcept_api/flowcept_controller.py`, so a `plugins:` block in
  `~/.flowcept/settings.yaml` can start it with zero code changes:

  ```yaml
  plugins:
    myfw:
      enabled: true
      kind: myfw
      workflow_name: "my-run"
  ```

  Only entries with `enabled: true` start; `kind` selects the class, and the
  controller propagates its `campaign_id` into the config
  (`Flowcept.__enter__`, around the `PLUGINS` loop).
- **Cross-framework composition**: implement a
  `from_academy_plugin(academy_plugin)` classmethod so your plugin can share a
  `campaign_id` with the others — compare
  `FlowceptLangGraphPlugin.from_academy_plugin` and
  `src/flowcept/agents/academy/academy_plugin.py`. When your framework's work
  is launched *by* another framework's agent, accept a `_source_agent_id`
  passed in the inputs and store it as `source_agent_id` in
  `custom_metadata` of your records — that is the explicit parent-child edge
  the cross-plugin tests check
  (`tests/agents/plugins/test_cross_plugin_linking.py`).

## 3. CLI-harness profile

For any tool that can run a command per lifecycle event, add a JSON profile to
`src/flowcept/agents/cli_harness/profiles/` — no code. The adapter
(`src/flowcept/agents/cli_harness/cli_harness_plugin.py`) reads it. Field
structure, from `src/flowcept/agents/cli_harness/profiles/codex.json`:

```json
{
  "harness": "codex",
  "events": {
    "exec-command-begin": "tool_pre",
    "exec-command-end": "tool_post",
    "agent-turn-complete": "turn_end",
    "session-start": "session_start"
  },
  "fields": {
    "session_id": ["session_id", "conversation_id", "id"],
    "tool_name": ["invocation.tool", "tool", "command"],
    "tool_input": ["invocation.arguments", "command", "arguments"]
  }
}
```

`events` maps the tool's event names to the normalized kinds in
`src/flowcept/agents/harness/vocab.py` (`session_start`, `prompt`, `tool_pre`,
`tool_post`, `tool_error`, `turn_end`, `session_end`, ...). `fields` maps each
normalized `HarnessEvent` attribute (`src/flowcept/agents/harness/events.py`)
to the source keys to try in order; dotted keys reach into nested objects.
Unmapped fields fall through to `DEFAULT_FIELDS` in the adapter, and unmapped
payload data survives in `custom_metadata.raw_event`. The hook command is then:

```bash
flowcept-harness hook --harness mytool --profile mytool
```

(`--profile` also accepts a filesystem path while you iterate.)

## 4. The record model to emit

Whatever the kind, the output is the same PROV-AGENT shape (details:
`src/flowcept/agents/harness/README.md`, constructors:
`src/flowcept/agents/harness/prov.py`):

- one **workflow** record per session/run (`subtype: agent_session`; nested
  runs get `subtype: subagent_session` + `parent_workflow_id`), with `status`
  written on open (`RUNNING`) and rewritten on close (`FINISHED`/`ERROR`);
- one **task** per turn (`subtype: ai_model_invocation`) with prompt/response
  in `used`/`generated` and token usage in `custom_metadata`;
- one **task** per tool call (`subtype: agent_tool`) with `activity_id` = tool
  name, inputs in `used`, results in `generated`, errors in `stderr`, and
  `parent_task_id` pointing at its turn;
- `campaign_id` on every record, identical across the run, so cross-framework
  queries are a single join.

The edges are the point: `parent_task_id` and `parent_workflow_id` are what
let a query walk from a bad output back to the prompt that caused it.

## 5. Required accompaniments

A plugin PR in this repo is code + tests + example + docs:

- **Tests** under `tests/agents/plugins/` (framework plugins) following
  `tests/agents/plugins/test_langgraph_plugin.py`: guard with
  `pytest.importorskip("<framework>")`, and monkeypatch `BaseInterceptor` in
  `flowcept.flowceptor.adapters.base_interceptor` with an in-memory capturing
  fake (`_CapturingInterceptor`) so no MQ, MongoDB, or network is needed.
  Harness-side capture is tested under `tests/harness/` instead.
- **Example** under `examples/agents/<name>/` — one runnable script, like
  `examples/agents/langgraph/langgraph_example.py` or
  `examples/agents/cli_harness/cli_harness_example.py`.
- **Docs**: extend `docs/agent_plugins.rst` or `docs/harness_plugins.rst`, the
  tables in `src/flowcept/agents/README.md`, and the plugin sections of the
  top-level `README.md`.

## 6. Lint rules

This repo runs ruff with `line-length = 120`, `E501` enforced, and pydocstyle
`D` rules under the **numpy** convention (see `[tool.ruff]` in
`pyproject.toml`): every module, class, and public function needs a numpy-style
docstring. Run before submitting:

```bash
.venv/bin/ruff check src/flowcept/agents/<name>/ tests/agents/plugins/ --fix
.venv/bin/ruff format src/flowcept/agents/<name>/
```
