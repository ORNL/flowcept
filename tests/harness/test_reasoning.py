"""Model reasoning ("thinking") capture across every harness source.

Reasoning is stored as ``generated.reasoning`` on the ``ai_model_invocation``
task it explains (turn or call granularity), with ``has_reasoning``,
``reasoning_chars`` and ``reasoning_redacted_blocks`` in ``custom_metadata``.
"""

from __future__ import annotations

import json

from flowcept.agents.claude_agent_sdk.claude_agent_sdk_plugin import ClaudeAgentTracer
from flowcept.agents.claude_code import claude_code_plugin as claude_code
from flowcept.agents.cli_harness import cli_harness_plugin as generic
from flowcept.agents.harness import SessionTracer
from flowcept.agents.harness.config import Config
from flowcept.agents.harness.reasoning import (
    extract_reasoning,
    extract_reasoning_detail,
    transcript_turn_reasoning,
)
from flowcept.agents.harness.vocab import AI_MODEL_INVOCATION, SUBAGENT_SESSION
from flowcept.agents.langchain.langchain_plugin import FlowceptCallbackHandler
from flowcept.agents.openai_agents.openai_agents_plugin import FlowceptTraceProcessor
from flowcept.agents.otel import otel_plugin as otel
from flowcept.agents.prov_analysis.core import analyze_agent_behavior


def invocations(records, activity_id=None):
    return [
        r
        for r in records
        if r.get("subtype") == AI_MODEL_INVOCATION and (activity_id is None or r.get("activity_id") == activity_id)
    ]


class Obj:
    def __init__(self, **fields):
        self.__dict__.update(fields)


# -- the extractor -------------------------------------------------------------


def test_extracts_anthropic_thinking_blocks():
    blocks = [
        {"type": "thinking", "thinking": "The test imports a removed helper.", "signature": "sig"},
        {"type": "text", "text": "Fixed."},
    ]
    assert extract_reasoning(blocks) == "The test imports a removed helper."


def test_counts_redacted_thinking_without_storing_it():
    blocks = [{"type": "redacted_thinking", "data": "opaque"}, {"type": "thinking", "thinking": "", "signature": "s"}]
    assert extract_reasoning_detail(blocks) == (None, 2)


def test_extracts_openai_responses_reasoning_summary():
    output = [
        {"type": "reasoning", "summary": [{"type": "summary_text", "text": "Compare both dates first."}]},
        {"type": "message", "content": [{"type": "output_text", "text": "Tuesday."}]},
    ]
    assert extract_reasoning(output) == "Compare both dates first."


def test_encrypted_only_responses_reasoning_is_redacted():
    assert extract_reasoning_detail([{"type": "reasoning", "summary": [], "encrypted_content": "gAAA"}]) == (None, 1)


def test_extracts_reasoning_content_from_chat_messages():
    assert extract_reasoning({"role": "assistant", "content": "42", "reasoning_content": "6 * 7"}) == "6 * 7"


def test_extracts_otel_semconv_reasoning_parts_from_json():
    messages = json.dumps(
        [
            {
                "role": "assistant",
                "parts": [{"type": "reasoning", "content": "Check units."}, {"type": "text", "content": "5 m"}],
            }
        ]
    )
    assert extract_reasoning(messages) == "Check units."


def test_reasoning_config_dicts_are_not_mistaken_for_reasoning():
    assert extract_reasoning({"model": "o5", "reasoning": {"effort": "high", "summary": "auto"}}) is None


def test_plain_text_is_not_reasoning():
    assert extract_reasoning("just a response") is None


# -- SessionTracer / recorder ----------------------------------------------------


def test_turn_records_reasoning_as_generated_output(config, buffer_records):
    with SessionTracer("my_agent", "s1", config=config) as tracer:
        tracer.prompt("why is CI red?")
        tracer.turn_end("A missing fixture.", reasoning="conftest.py was deleted in the last commit.")

    turn = invocations(buffer_records(), "agent_turn")[0]
    assert turn["generated"] == {
        "response": "A missing fixture.",
        "reasoning": "conftest.py was deleted in the last commit.",
    }
    meta = turn["custom_metadata"]
    assert meta["has_reasoning"] is True
    assert meta["reasoning_chars"] == len("conftest.py was deleted in the last commit.")


def test_llm_call_records_reasoning(config, buffer_records):
    with SessionTracer("my_agent", "s1", config=config) as tracer:
        tracer.prompt("q")
        tracer.llm_call(prompt="q", response="a", reasoning="r", reasoning_redacted=1)
        tracer.turn_end("a")

    call = invocations(buffer_records(), "llm_interaction")[0]
    assert call["generated"]["reasoning"] == "r"
    assert call["custom_metadata"]["reasoning_redacted_blocks"] == 1


def test_no_reasoning_leaves_records_unchanged(config, buffer_records):
    with SessionTracer("my_agent", "s1", config=config) as tracer:
        tracer.prompt("q")
        tracer.turn_end("a")

    turn = invocations(buffer_records(), "agent_turn")[0]
    assert turn["generated"] == {"response": "a"}
    assert "has_reasoning" not in turn["custom_metadata"]


def test_capture_reasoning_off_keeps_only_shape(tmp_path, buffer_records):
    cfg = Config(home=tmp_path / "home", capture_reasoning=False)
    with SessionTracer("my_agent", "s1", config=cfg) as tracer:
        tracer.prompt("q")
        tracer.turn_end("a", reasoning="secret plan")

    records = []
    for path in cfg.buffers_dir.glob("*.jsonl"):
        records += [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    reasoning = invocations(records, "agent_turn")[0]["generated"]["reasoning"]
    assert reasoning["_summary"] is True and reasoning["chars"] == len("secret plan")
    assert "secret plan" not in json.dumps(records)


def test_reasoning_is_redacted_like_any_other_text(config, buffer_records):
    with SessionTracer("my_agent", "s1", config=config) as tracer:
        tracer.prompt("q")
        tracer.turn_end("a", reasoning="I will use sk-ant-abcdefghijklmnopqrstuv to call the API.")

    reasoning = invocations(buffer_records(), "agent_turn")[0]["generated"]["reasoning"]
    assert "sk-ant-abcdefghijklmnop" not in reasoning


# -- Claude Code (transcript) -----------------------------------------------------


def _write_transcript(path, entries):
    path.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
    return str(path)


def _assistant(*blocks, sidechain=False):
    return {"type": "assistant", "isSidechain": sidechain, "message": {"role": "assistant", "content": list(blocks)}}


def _user(content, **extra):
    return {"type": "user", "message": {"role": "user", "content": content}, **extra}


def test_transcript_reads_only_the_current_turn(tmp_path):
    path = _write_transcript(
        tmp_path / "t.jsonl",
        [
            _user("first question"),
            _assistant({"type": "thinking", "thinking": "old turn thought"}),
            _user("second question"),
            _assistant({"type": "thinking", "thinking": "Need to read the file."}, {"type": "tool_use", "id": "t1"}),
            _user([{"type": "tool_result", "tool_use_id": "t1", "content": "..."}]),
            _assistant({"type": "thinking", "thinking": "Now edit line 3."}),
            _assistant({"type": "thinking", "thinking": "subagent thought"}, sidechain=True),
            _assistant({"type": "text", "text": "Done."}),
        ],
    )
    text, redacted = transcript_turn_reasoning(path)
    assert text == "Need to read the file.\n\nNow edit line 3."
    assert redacted == 0


def test_transcript_counts_thinking_with_no_visible_text(tmp_path):
    path = _write_transcript(
        tmp_path / "t.jsonl", [_user("q"), _assistant({"type": "thinking", "thinking": "", "signature": "abc"})]
    )
    assert transcript_turn_reasoning(path) == (None, 1)


def test_missing_transcript_is_harmless():
    assert transcript_turn_reasoning("/nonexistent/transcript.jsonl") == (None, 0)
    assert transcript_turn_reasoning(None) == (None, 0)


def test_claude_code_stop_hook_records_reasoning_from_transcript(config, buffer_records, tmp_path):
    transcript = _write_transcript(
        tmp_path / "s.jsonl",
        [_user("rename foo"), _assistant({"type": "thinking", "thinking": "foo is used in 3 files."})],
    )
    base = {"session_id": "cc-1", "cwd": "/tmp/proj", "transcript_path": transcript}
    claude_code.handle({**base, "hook_event_name": "UserPromptSubmit", "prompt": "rename foo"}, config)
    claude_code.handle({**base, "hook_event_name": "Stop", "last_assistant_message": "Renamed."}, config)

    turn = invocations(buffer_records(), "agent_turn")[0]
    assert turn["generated"]["reasoning"] == "foo is used in 3 files."
    assert turn["generated"]["response"] == "Renamed."


def test_claude_code_subagent_stop_reads_the_subagent_transcript(config, buffer_records, tmp_path):
    sub = _write_transcript(
        tmp_path / "agent.jsonl",
        [
            _user("find callers", isSidechain=True),
            _assistant({"type": "thinking", "thinking": "grep for foo("}, sidechain=True),
        ],
    )
    base = {"session_id": "cc-2", "cwd": "/tmp/proj"}
    claude_code.handle({**base, "hook_event_name": "UserPromptSubmit", "prompt": "go"}, config)
    claude_code.handle({**base, "hook_event_name": "SubagentStart", "agent_id": "a1", "agent_type": "Explore"}, config)
    claude_code.handle(
        {
            **base,
            "hook_event_name": "SubagentStop",
            "agent_id": "a1",
            "agent_type": "Explore",
            "agent_transcript_path": sub,
        },
        config,
    )

    sub_wf = [r for r in buffer_records() if r.get("subtype") == SUBAGENT_SESSION][-1]
    assert sub_wf["generated"]["reasoning"] == "grep for foo("
    assert sub_wf["custom_metadata"]["has_reasoning"] is True


def test_claude_code_skips_transcript_when_reasoning_is_off(tmp_path, monkeypatch):
    cfg = Config(home=tmp_path / "home", capture_reasoning=False)
    called = []
    monkeypatch.setattr(claude_code, "transcript_turn_reasoning", lambda *a, **k: called.append(1) or (None, 0))
    claude_code.handle({"hook_event_name": "Stop", "session_id": "x", "transcript_path": "/t"}, cfg)
    assert called == []


# -- Claude Agent SDK -------------------------------------------------------------


def test_claude_agent_sdk_thinking_blocks_go_on_the_turn(config, buffer_records):
    with ClaudeAgentTracer(config=config, prompt="add a test") as tracer:
        tracer.handle(
            Obj(
                model="claude-opus-5",
                content=[Obj(thinking="Which module lacks coverage?", signature="s"), Obj(text="Adding one.")],
            )
        )
        tracer.handle(Obj(result="done", usage={"output_tokens": 5}, is_error=False, session_id=None))

    turn = invocations(buffer_records(), "agent_turn")[0]
    assert turn["generated"]["reasoning"] == "Which module lacks coverage?"
    # A thinking block is not a tool call.
    assert not [r for r in buffer_records() if r.get("subtype") == "agent_tool"]


# -- OpenAI Agents SDK ------------------------------------------------------------


def test_openai_agents_response_span_reasoning_summary(config, buffer_records):
    processor = FlowceptTraceProcessor(config)
    trace = Obj(trace_id="tr_r", group_id="g", name="run")
    processor.on_trace_start(trace)
    response = Obj(
        model="o5",
        usage=None,
        output_text="Paris",
        output=[
            {"type": "reasoning", "summary": [{"type": "summary_text", "text": "Capital of France."}]},
            {"type": "message", "content": [{"type": "output_text", "text": "Paris"}]},
        ],
    )
    span = Obj(
        span_id="sp_r",
        trace_id="tr_r",
        parent_id=None,
        error=None,
        span_data=Obj(type="response", response=response, input="capital?"),
        started_at="2026-08-19T10:00:00+00:00",
        ended_at="2026-08-19T10:00:01+00:00",
    )
    processor.on_span_start(span)
    processor.on_span_end(span)
    processor.on_trace_end(trace)

    call = invocations(buffer_records(), "llm_interaction")[0]
    assert call["generated"]["reasoning"] == "Capital of France."


# -- LangChain --------------------------------------------------------------------


def test_langchain_reasoning_on_call_and_turn(config, buffer_records):
    message = Obj(
        content=[{"type": "thinking", "thinking": "2+2 is basic."}, {"type": "text", "text": "4"}],
        additional_kwargs={},
        usage_metadata=None,
    )
    result = Obj(generations=[[Obj(text="4", message=message)]], llm_output=None)

    handler = FlowceptCallbackHandler("lc-1", config=config)
    handler.on_chain_start({"name": "Agent"}, {"input": "2+2"}, run_id="r0")
    handler.on_llm_start({"name": "ChatAnthropic"}, ["2+2"], run_id="r1", parent_run_id="r0")
    handler.on_llm_end(result, run_id="r1")
    handler.on_chain_end({"output": "4"}, run_id="r0")
    handler.close()

    records = buffer_records()
    assert invocations(records, "llm_interaction")[0]["generated"]["reasoning"] == "2+2 is basic."
    assert invocations(records, "agent_turn")[0]["generated"]["reasoning"] == "2+2 is basic."


def test_langchain_reasoning_content_in_additional_kwargs(config, buffer_records):
    message = Obj(content="4", additional_kwargs={"reasoning_content": "simple sum"}, usage_metadata=None)
    result = Obj(generations=[[Obj(text="4", message=message)]], llm_output=None)
    handler = FlowceptCallbackHandler("lc-2", config=config)
    handler.on_llm_start({"name": "ChatDeepSeek"}, ["2+2"], run_id="r1")
    handler.on_llm_end(result, run_id="r1")
    handler.close()
    assert invocations(buffer_records(), "llm_interaction")[0]["generated"]["reasoning"] == "simple sum"


# -- OpenTelemetry ----------------------------------------------------------------


def test_otel_output_messages_reasoning(config, buffer_records):
    otel.ingest_spans(
        [
            {
                "name": "chat",
                "attributes": {
                    "gen_ai.conversation.id": "conv-r",
                    "gen_ai.operation.name": "chat",
                    "gen_ai.output.messages": json.dumps(
                        [{"role": "assistant", "parts": [{"type": "reasoning", "content": "Check the units."}]}]
                    ),
                },
                "start_time": 1_700_000_000_000_000_000,
                "end_time": 1_700_000_001_000_000_000,
                "context": {"span_id": "r1"},
                "status": {"status_code": "OK"},
            }
        ],
        config,
    )
    assert invocations(buffer_records())[0]["generated"]["reasoning"] == "Check the units."


# -- generic CLI harnesses ----------------------------------------------------------


def test_generic_harness_reasoning_key(config, buffer_records):
    generic.handle({"event": "user-message", "session_id": "g1", "message": "hi"}, config, harness="codex")
    generic.handle(
        {"event": "agent-turn-complete", "session_id": "g1", "last_agent_message": "hello", "reasoning": "greet back"},
        config,
        harness="codex",
    )
    assert invocations(buffer_records(), "agent_turn")[0]["generated"]["reasoning"] == "greet back"


# -- provenance analysis ------------------------------------------------------------


def test_analyze_agent_behavior_counts_reasoning(config, buffer_records):
    with SessionTracer("my_agent", "s1", config=config) as tracer:
        tracer.prompt("q1")
        tracer.turn_end("a1", reasoning="abc")
        tracer.prompt("q2")
        tracer.turn_end("a2")

    agents = analyze_agent_behavior(buffer_records())["agents"]
    entry = next(iter(agents.values()))
    assert entry["invocations_with_reasoning"] == 1
    assert entry["reasoning_chars"] == 3


def test_stop_hook_waits_for_late_transcript_entries(config, buffer_records, tmp_path):
    """Claude Code fires Stop before flushing the turn's last entries.

    Observed on Claude Code 2.1.x: the payload already has
    ``last_assistant_message`` while the transcript is still missing the final
    thinking + text entries. The hook must wait (bounded) for them.
    """
    import threading
    import time

    path = tmp_path / "late.jsonl"
    _write_transcript(path, [_user("which is last?")])

    def flush_later():
        time.sleep(0.2)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(_assistant({"type": "thinking", "thinking": "", "signature": "x" * 64})) + "\n")
            fh.write(json.dumps(_assistant({"type": "text", "text": "gamma comes last."})) + "\n")

    writer = threading.Thread(target=flush_later)
    writer.start()
    base = {"session_id": "cc-late", "cwd": "/tmp/proj", "transcript_path": str(path)}
    claude_code.handle({**base, "hook_event_name": "UserPromptSubmit", "prompt": "which is last?"}, config)
    claude_code.handle({**base, "hook_event_name": "Stop", "last_assistant_message": "gamma comes last."}, config)
    writer.join()

    turn = invocations(buffer_records(), "agent_turn")[0]
    assert turn["custom_metadata"]["has_reasoning"] is True
    assert turn["custom_metadata"]["reasoning_redacted_blocks"] == 1


def test_transcript_wait_is_bounded(tmp_path):
    """If the expected text never lands, the reader gives up at the deadline."""
    import time

    path = _write_transcript(tmp_path / "t.jsonl", [_user("q")])
    started = time.monotonic()
    assert transcript_turn_reasoning(path, expect_text="never written", wait_s=0.3) == (None, 0)
    assert 0.25 <= time.monotonic() - started < 1.5


# -- Codex (hooks + rollout transcript) ---------------------------------------------


def _codex_rollout(path, turns):
    """Write a Codex rollout file. ``turns`` is a list of (summaries, answer)."""
    lines = [{"type": "session_meta", "payload": {"id": "s", "cwd": "/w"}}]
    for summaries, answer in turns:
        lines.append({"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t"}})
        lines.append({"type": "response_item", "payload": {"type": "message", "role": "user", "content": []}})
        lines.append(
            {
                "type": "response_item",
                "payload": {
                    "type": "reasoning",
                    "summary": [{"type": "summary_text", "text": s} for s in summaries],
                    "encrypted_content": "gAAA",
                },
            }
        )
        lines.append(
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": answer}],
                },
            }
        )
        lines.append({"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": answer}})
    path.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    return str(path)


def test_codex_rollout_reads_only_the_last_turn(tmp_path):
    path = _codex_rollout(tmp_path / "rollout.jsonl", [(["old"], "a1"), (["Factor it.", "17 x 23."], "No.")])
    assert transcript_turn_reasoning(path, expect_text="No.") == ("Factor it.\n\n17 x 23.", 0)


def test_codex_rollout_empty_summary_is_counted(tmp_path):
    path = _codex_rollout(tmp_path / "rollout.jsonl", [([], "No.")])
    assert transcript_turn_reasoning(path) == (None, 1)


def test_codex_hook_payloads_record_response_and_reasoning(config, buffer_records, tmp_path):
    """Payload shapes as sent by Codex 0.175 hooks (hooks.json), observed live."""
    rollout = _codex_rollout(tmp_path / "rollout.jsonl", [(["391 = 17 x 23."], "No, 391 is composite.")])
    base = {"session_id": "cx-1", "cwd": "/w", "transcript_path": rollout, "model": "gpt-5-mini"}
    generic.handle(
        {**base, "hook_event_name": "SessionStart", "source": "startup"}, config, harness="codex", profile="codex"
    )
    generic.handle(
        {**base, "hook_event_name": "UserPromptSubmit", "turn_id": "t1", "prompt": "is 391 prime?"},
        config,
        harness="codex",
        profile="codex",
    )
    generic.handle(
        {**base, "hook_event_name": "Stop", "turn_id": "t1", "last_assistant_message": "No, 391 is composite."},
        config,
        harness="codex",
        profile="codex",
    )

    turn = invocations(buffer_records(), "agent_turn")[0]
    assert turn["used"]["prompt"] == "is 391 prime?"
    assert turn["generated"] == {"response": "No, 391 is composite.", "reasoning": "391 = 17 x 23."}


# -- OpenCode (JS bridge plugin) ------------------------------------------------------


def test_opencode_bridge_payloads_record_reasoning(config, buffer_records):
    """Payloads exactly as the bridge plugin (cli_harness/opencode/flowcept.js) sends them."""
    base = {"sessionID": "oc-1", "directory": "/w"}
    for payload in (
        {**base, "event": "session.created"},
        {**base, "event": "user.prompt", "messageID": "m1", "model": "argo/claude-haiku-4-5", "text": "is 391 prime?"},
        {**base, "event": "tool.execute.before", "tool": "read", "callID": "c1", "args": {"filePath": "x"}},
        {
            **base,
            "event": "tool.execute.after",
            "tool": "read",
            "callID": "c1",
            "args": {"filePath": "x"},
            "output": "ok",
        },
        {**base, "event": "session.idle", "model": "argo/claude-haiku-4-5", "response": "No.", "reasoning": "17 x 23"},
        {**base, "event": "session.deleted", "reason": "dispose"},
    ):
        generic.handle(payload, config, harness="opencode", profile="opencode")

    records = buffer_records()
    turn = invocations(records, "agent_turn")[0]
    assert turn["used"]["prompt"] == "is 391 prime?"
    assert turn["generated"] == {"response": "No.", "reasoning": "17 x 23"}
    assert turn["custom_metadata"]["tool_call_count"] == 1
    assert [r["activity_id"] for r in records if r.get("subtype") == "agent_tool"] == ["read"]
    assert [r["status"] for r in records if r.get("type") == "workflow"][-1] == "FINISHED"


def test_opencode_bridge_plugin_runs_under_node(tmp_path):
    """Load the real JS plugin in Node, feed it OpenCode-shaped events, check what it sends."""
    import shutil
    import subprocess
    import sys
    from pathlib import Path

    import pytest

    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    bridge = Path(generic.__file__).parent / "opencode" / "flowcept.js"
    sink = tmp_path / "payloads.jsonl"
    fake_hook = tmp_path / "fake_hook.py"
    fake_hook.write_text(
        f"import sys\nopen({str(sink)!r}, 'a').write(sys.stdin.read() + '\\n')\n",
        encoding="utf-8",
    )
    wrapper = tmp_path / "fake-flowcept-harness"
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake_hook}"\n', encoding="utf-8")
    wrapper.chmod(0o755)
    driver = tmp_path / "driver.mjs"
    driver.write_text(
        f"""
import {{ FlowceptPlugin }} from {json.dumps(bridge.as_uri())};
const h = await FlowceptPlugin({{ directory: "/w" }});
const ev = (type, properties) => h.event({{ event: {{ type, properties }} }});
await ev("session.created", {{ info: {{ id: "s1" }} }});
await h["chat.message"]({{ sessionID: "s1", messageID: "u1", model: {{ providerID: "argo", modelID: "haiku" }} }},
                        {{ message: {{}}, parts: [{{ type: "text", text: "is 391 prime?" }}] }});
await ev("message.updated", {{ info: {{ id: "a1", sessionID: "s1", role: "assistant", providerID: "argo", modelID: "haiku" }} }});
await ev("message.part.updated", {{ part: {{ id: "p1", sessionID: "s1", messageID: "a1", type: "reasoning", text: "Try 17" }} }});
await ev("message.part.updated", {{ part: {{ id: "p1", sessionID: "s1", messageID: "a1", type: "reasoning", text: "Try 17: 17 x 23 = 391." }} }});
await ev("message.part.updated", {{ part: {{ id: "p2", sessionID: "s1", messageID: "a1", type: "text", text: "No." }} }});
await ev("session.idle", {{ sessionID: "s1" }});
await h.dispose();
""",
        encoding="utf-8",
    )
    proc = subprocess.run(
        [node, str(driver)],
        env={"PATH": "/usr/bin:/bin", "FLOWCEPT_HARNESS_CMD": str(wrapper)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    sent = [json.loads(line) for line in sink.read_text().splitlines() if line.strip()]
    assert [p["event"] for p in sent] == ["session.created", "user.prompt", "session.idle", "session.deleted"]
    idle = sent[2]
    # Only the latest text of each streamed part is kept.
    assert idle["reasoning"] == "Try 17: 17 x 23 = 391."
    assert idle["response"] == "No."
    assert idle["model"] == "argo/haiku"


# -- Gemini CLI (hooks + session file) ------------------------------------------------


def _gemini_session(path, records):
    """Write a Gemini CLI session file (line shapes observed from Gemini CLI 0.73)."""
    lines = [{"sessionId": "g", "projectHash": "h", "startTime": "t", "kind": "main"}, *records]
    path.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    return str(path)


def _gemini_msg(mid, type_, content, thoughts=None):
    msg = {"id": mid, "timestamp": "t", "type": type_, "content": content}
    if thoughts is not None:
        msg["thoughts"] = [{"subject": s, "description": d, "timestamp": "t"} for s, d in thoughts]
    return msg


def test_gemini_session_reads_only_the_last_turn(tmp_path):
    path = _gemini_session(
        tmp_path / "session.jsonl",
        [
            _gemini_msg("u1", "user", [{"text": "first"}]),
            _gemini_msg("g1", "gemini", "a1", [("Old", "old thought")]),
            {"$set": {"lastUpdated": "t"}},
            _gemini_msg("u2", "user", [{"text": "is 391 prime?"}]),
            _gemini_msg("g2", "gemini", "", [("Checking 391", "17 x 23 = 391.")]),
            # The same message appended again once its text arrived: last copy wins.
            _gemini_msg("g2", "gemini", "No.", [("Checking 391", "17 x 23 = 391.")]),
        ],
    )
    assert transcript_turn_reasoning(path, expect_text="No.") == ("**Checking 391**\n17 x 23 = 391.", 0)


def test_gemini_hook_payloads_record_reasoning(config, buffer_records, tmp_path):
    """Payload shapes as sent by Gemini CLI 0.73 hooks, observed from the real CLI."""
    session = _gemini_session(
        tmp_path / "session.jsonl",
        [_gemini_msg("u1", "user", [{"text": "is 391 prime?"}]), _gemini_msg("g1", "gemini", "No.", [("", "17 x 23")])],
    )
    base = {"session_id": "gm-1", "cwd": "/w", "transcript_path": session, "timestamp": "t"}
    for payload in (
        {**base, "hook_event_name": "SessionStart", "source": "startup"},
        {**base, "hook_event_name": "BeforeAgent", "prompt": "is 391 prime?"},
        {**base, "hook_event_name": "BeforeTool", "tool_name": "read_file", "tool_input": {"absolute_path": "/w/x"}},
        {
            **base,
            "hook_event_name": "AfterTool",
            "tool_name": "read_file",
            "tool_input": {"absolute_path": "/w/x"},
            "tool_response": {"llmContent": "ok"},
        },
        {
            **base,
            "hook_event_name": "AfterAgent",
            "prompt": "is 391 prime?",
            "prompt_response": "No.",
            "stop_hook_active": False,
        },
        {**base, "hook_event_name": "SessionEnd", "reason": "exit"},
    ):
        generic.handle(payload, config, harness="gemini_cli", profile="gemini")

    records = buffer_records()
    turn = invocations(records, "agent_turn")[0]
    assert turn["used"]["prompt"] == "is 391 prime?"
    assert turn["generated"] == {"response": "No.", "reasoning": "17 x 23"}
    assert [r["activity_id"] for r in records if r.get("subtype") == "agent_tool"] == ["read_file"]
    assert [r["status"] for r in records if r.get("type") == "workflow"][-1] == "FINISHED"


def test_tool_calls_without_ids_are_paired_by_name(config, buffer_records):
    """Gemini CLI tool hooks carry no call id; start and end still pair up."""
    base = {"session_id": "gm-2", "cwd": "/w"}
    generic.handle(
        {**base, "hook_event_name": "BeforeAgent", "prompt": "go"}, config, harness="gemini_cli", profile="gemini"
    )
    generic.handle(
        {**base, "hook_event_name": "BeforeTool", "tool_name": "read_file", "tool_input": {"absolute_path": "/a"}},
        config,
        harness="gemini_cli",
        profile="gemini",
    )
    generic.handle(
        {
            **base,
            "hook_event_name": "AfterTool",
            "tool_name": "read_file",
            "tool_input": {"absolute_path": "/a"},
            "tool_response": "ok",
        },
        config,
        harness="gemini_cli",
        profile="gemini",
    )
    tool = [r for r in buffer_records() if r.get("subtype") == "agent_tool"][0]
    assert tool["custom_metadata"]["duration_known"] is True
    assert tool["used"] == {"absolute_path": "/a"}
